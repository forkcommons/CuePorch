"""Verify automatic Vimeo Event Series discovery, pagination and fallback safety."""

from contextlib import ExitStack, contextmanager
import csv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import secrets
import sqlite3
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from institution import create_app
import vimeo_event_series
from vimeo_event_series import BOUNDARY
from vimeo_transfer import Source


ACCOUNT = "/users/10"
DISCOVER = "/api/migration/event-series/discover"


class VimeoSeriesFixture:
    """A deterministic, local Vimeo Event Series API fixture."""

    def __init__(self, *, series=None, events=None, videos=None, page_sizes=None,
                 status_overrides=None, field_reject=None, total_offsets=None,
                 next_overrides=None):
        self.series = list(series or [])
        self.events = {key: list(value) for key, value in (events or {}).items()}
        self.videos = {key: list(value) for key, value in (videos or {}).items()}
        self.page_sizes = dict(page_sizes or {})
        self.status_overrides = dict(status_overrides or {})
        self.field_reject = set(field_reject or ())
        self.total_offsets = dict(total_offsets or {})
        self.next_overrides = dict(next_overrides or {})
        self.requests = []

    def respond(self, path, query, headers):
        authorization = headers.get("Authorization")
        self.requests.append((path, query, authorization))
        if authorization != "Bearer cueporch-fixture":
            return 401, {}, {"error": "unauthorized"}
        if path in self.status_overrides:
            status = self.status_overrides[path]
            extra = {"Retry-After": "0"} if status == 429 else {}
            return status, extra, {"error": status}
        if path in self.field_reject and query.get("fields"):
            return 400, {}, {"error": "unsupported fields"}
        if path == ACCOUNT + "/event_series":
            items = self.series
        elif path in self.events:
            items = self.events[path]
        elif path in self.videos:
            items = self.videos[path]
        else:
            return 404, {}, {"error": "not found"}
        return self.page(path, items, query)

    def page(self, path, items, query):
        page = int(query.get("page", ["1"])[0])
        size = self.page_sizes.get(path, 100)
        start = (page - 1) * size
        chunk = items[start:start + size]
        total = len(items) + self.total_offsets.get(path, 0)
        following = None
        if start + size < len(items):
            following = f"{path}?per_page=100&page={page + 1}"
        if path in self.next_overrides:
            override = self.next_overrides[path]
            following = override(page) if callable(override) else override
        return 200, {}, dict(
            total=total, page=page, per_page=size, data=chunk,
            paging=dict(next=following, previous=None, first=f"{path}?page=1",
                        last=f"{path}?page={page}"),
        )


class SeriesAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        status, extra_headers, payload = self.server.fixture.respond(
            parts.path, query, {"Authorization": self.headers.get("Authorization")})
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in extra_headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@contextmanager
def series_server(fixture):
    server = ThreadingHTTPServer(("127.0.0.1", 0), SeriesAPIHandler)
    server.fixture = fixture
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        worker.join(5)
        server.server_close()


def build_workspace(tmp_path, monkeypatch, *, simulation=None, events=("801", "802")):
    home = tmp_path / "collection"
    (home / "objects").mkdir(parents=True)
    (home / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8"
    )
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    vimeo = tmp_path / "workspace-vimeo"
    vimeo.mkdir()
    (vimeo / "migration.json").write_text(
        json.dumps({"institution": "station", "source": "https://api.vimeo.com",
                    "account": ACCOUNT}),
        encoding="utf-8",
    )
    manifest = {
        "institution": "station", "schema": 1, "works": [],
        "showcases": [], "channels": [], "groups": [], "folders": [],
        "live_event_archives": [
            {"source_id": source_id, "title": f"Council live {source_id}",
             "issues": [], "recordings": []}
            for source_id in events
        ],
        "source_profile": {"name": "Station"},
    }
    (vimeo / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "workspace-vimeo-progress.json").write_text(
        json.dumps({"state": "transferred"}), encoding="utf-8"
    )
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    app = create_app(home, database, operator, "station", simulation=simulation)
    return app, database, operator, {"Authorization": f"Bearer {operator}"}


def close_extensions(cleanup, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)


def add_event_mapping(database, source_id):
    uid = f"event-{source_id}"
    with sqlite3.connect(database) as con:
        con.execute("INSERT INTO live_event VALUES(?,?,?,?,NULL,?)",
                    (uid, f"event-{source_id}", "revision", "{}", "2026-12-18"))
        con.execute("INSERT INTO vimeo_live_event_cutover VALUES(?,?,?)",
                    (ACCOUNT, source_id, uid))
    return uid


def inventory(series):
    return {"version": 1, "account": ACCOUNT, "series": series}


def entry(source_id, *, title="Council program", event_ids=("801",), complete=True, **extra):
    return {"source_id": source_id, "title": title, "event_ids": list(event_ids),
            "membership_complete": complete} | extra


def series_item(source_id, title, *, description=None, **extra):
    item = {"uri": f"/event_series/{source_id}", "name": title}
    if description is not None:
        item["description"] = description
    item.update(extra)
    return item


def event_item(source_id, title=None, **extra):
    return {"uri": f"/live_events/{source_id}", "title": title or f"Event {source_id}", **extra}


def video_items(*ids):
    return [{"uri": f"/videos/{video_id}"} for video_id in ids]


def test_discovery_multi_page_reconstructs_private_drafts(tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture(
        series=[
            series_item("series-a", "Council Sessions", description="Regular meetings"),
            series_item(
                "series-b", "Unmapped Program",
                metadata={"connections": {"events": {
                    "uri": "/event_series/series-b/events", "total": 1}}},
            ),
            series_item("series-c", "Single Event Series"),
        ],
        events={
            "/users/10/event_series/series-a/events": [
                event_item("801", "Opening night"),
                event_item("802", "Budget hearing"),
                event_item("803", "Closing session"),
            ],
            "/event_series/series-b/events": [event_item("810", "Pending event")],
            "/users/10/event_series/series-c/events": [event_item("802", "Budget hearing")],
        },
        videos={
            "/users/10/live_events/801/videos": video_items("71", "72"),
            "/live_events/802/videos": video_items("73"),
            "/users/10/live_events/803/videos": [],
            "/users/10/live_events/810/videos": [],
        },
        page_sizes={
            "/users/10/event_series": 2,
            "/users/10/event_series/series-a/events": 2,
            "/users/10/live_events/801/videos": 1,
        },
        field_reject={"/users/10/event_series", "/users/10/event_series/series-a/events"},
    )
    with series_server(fixture) as server, ExitStack() as cleanup:
        app, database, operator, auth = build_workspace(
            tmp_path, monkeypatch, simulation=f"http://127.0.0.1:{server.server_port}")
        close_extensions(cleanup, app)
        for source_id in ("801", "802", "803"):
            add_event_mapping(database, source_id)
        client = app.test_client()

        response = client.post(DISCOVER, headers=auth, json={})
        assert response.status_code == 200, response.get_data(as_text=True)
        result = response.get_json()
        assert result["discovery"]["state"] == "available"
        assert result["discovery"]["http_status"] == 200
        assert result["discovery"]["series_count"] == 3
        assert result["discovery"]["truncated"] is False
        assert result["discovery"]["issues"] == []
        assert result["boundary"] == BOUNDARY
        assert "private" in response.headers["Cache-Control"]
        assert "no-store" in response.headers["Cache-Control"]

        states = {item["source_id"]: item for item in result["series"]}
        assert states["series-a"]["state"] == "mapped"
        assert states["series-a"]["target"]
        assert states["series-a"]["event_count"] == 3
        assert states["series-b"]["state"] == "event mappings needed"
        assert states["series-b"]["missing"] == ["810"]
        assert states["series-b"]["target"] is None
        assert states["series-c"]["state"] == "mapped"
        assert states["series-c"]["target"]

        discovered = {item["source_id"]: item for item in result["discovered"]}
        series_a = discovered["series-a"]
        assert series_a["membership_complete"] is True
        assert series_a["event_ids"] == ["801", "802", "803"]
        assert series_a["video_count"] == 3
        assert [event["source_id"] for event in series_a["events"]] == ["801", "802", "803"]
        assert series_a["events"][0]["video_ids"] == ["71", "72"]
        assert series_a["events"][1]["video_ids"] == ["73"]
        assert series_a["events"][2]["video_ids"] == []

        with sqlite3.connect(database) as con:
            pages = con.execute("SELECT id, settings FROM live_series_page").fetchall()
            definitions = {
                row[0]: json.loads(row[1]) for row in con.execute(
                    "SELECT source_id, definition FROM vimeo_event_series_cutover").fetchall()
            }
        assert len(pages) == 2
        settings = {row[0]: json.loads(row[1]) for row in pages}
        local_a = settings[states["series-a"]["target"]]
        assert local_a["visibility"] == "private"
        assert local_a["title"] == "Council Sessions"
        assert local_a["description"] == "Regular meetings"
        assert local_a["events"] == ["event-801", "event-802", "event-803"]
        assert definitions["series-a"]["description"] == "Regular meetings"
        assert definitions["series-b"]["description"] is None
        assert definitions["series-c"]["description"] is None

        assert all(authorization == "Bearer cueporch-fixture"
                   for _, _, authorization in fixture.requests)
        series_calls = [query for path, query, _ in fixture.requests
                        if path == "/users/10/event_series"]
        assert len(series_calls) == 3
        assert "fields" in series_calls[0]
        assert "fields" not in series_calls[1]
        assert any(path == "/live_events/802/videos" for path, _, _ in fixture.requests)
        assert any(path == "/event_series/series-b/events" for path, _, _ in fixture.requests)

        status = client.get("/api/migration", headers=auth).get_json()
        assert status["event_series_boundary"] == BOUNDARY
        resources = client.get("/api/migration/resources.csv", headers=auth)
        rows = {row["source_id"]: row for row in
                csv.DictReader(io.StringIO(resources.get_data(as_text=True)))
                if row["resource"] == "event series"}
        assert rows["series-b"]["state"] == "event mappings needed"
        assert "Unmapped Vimeo event IDs: 810" in rows["series-b"]["detail"]


def test_discovery_repeat_is_idempotent_and_preserves_local_edits(tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture(
        series=[series_item("series-a", "Council Sessions")],
        events={"/users/10/event_series/series-a/events": [event_item("801"), event_item("802")]},
        videos={
            "/users/10/live_events/801/videos": video_items("71"),
            "/users/10/live_events/802/videos": video_items("72"),
        },
    )
    with series_server(fixture) as server, ExitStack() as cleanup:
        app, database, operator, auth = build_workspace(
            tmp_path, monkeypatch, simulation=f"http://127.0.0.1:{server.server_port}")
        close_extensions(cleanup, app)
        for source_id in ("801", "802"):
            add_event_mapping(database, source_id)
        client = app.test_client()

        first = client.post(DISCOVER, headers=auth, json={})
        assert first.status_code == 200, first.get_data(as_text=True)
        first_series = first.get_json()["series"][0]
        assert first_series["state"] == "mapped"
        target = first_series["target"]
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 1
            definition = con.execute(
                "SELECT definition FROM vimeo_event_series_cutover").fetchone()[0]

        second = client.post(DISCOVER, headers=auth, json={})
        assert second.status_code == 200, second.get_data(as_text=True)
        second_series = second.get_json()["series"][0]
        assert second_series["state"] == "mapped"
        assert second_series["target"] == target
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 1
            assert con.execute(
                "SELECT definition FROM vimeo_event_series_cutover").fetchone()[0] == definition

        with sqlite3.connect(database) as con:
            settings = json.loads(con.execute(
                "SELECT settings FROM live_series_page WHERE id=?", (target,)).fetchone()[0])
            settings["title"] = "Locally edited series"
            con.execute("UPDATE live_series_page SET settings=? WHERE id=?",
                        (json.dumps(settings), target))

        third = client.post(DISCOVER, headers=auth, json={})
        third_series = third.get_json()["series"][0]
        assert third_series["state"] == "destination differs"
        assert third_series["target"] == target
        assert "Local edits are preserved" in third_series["detail"]
        with sqlite3.connect(database) as con:
            saved = json.loads(con.execute(
                "SELECT settings FROM live_series_page WHERE id=?", (target,)).fetchone()[0])
        assert saved["title"] == "Locally edited series"

        with sqlite3.connect(database) as con:
            con.execute("DELETE FROM live_series_page WHERE id=?", (target,))
        fourth = client.post(DISCOVER, headers=auth, json={})
        fourth_series = fourth.get_json()["series"][0]
        assert fourth_series["state"] == "removed locally"
        assert fourth_series["target"] is None
        assert "deleted locally" in fourth_series["detail"]
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 0


def test_discovery_partial_and_denied_member_pages_mark_incomplete(tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture(
        series=[
            series_item("partial-series", "Partial Series"),
            series_item("denied-series", "Denied Series"),
            series_item("video-denied", "Video Denied"),
            series_item(
                "total-series", "Total Mismatch",
                metadata={"connections": {"events": {
                    "uri": "/users/10/event_series/total-series/events", "total": 3}}},
            ),
            series_item(
                "unsafe-series", "Unsafe Connection",
                metadata={"connections": {"events": {
                    "uri": "https://evil.example/events", "total": 1}}},
            ),
            series_item("stable-series", "Stable Series"),
        ],
        events={
            "/users/10/event_series/partial-series/events": [event_item("801"), event_item("802")],
            "/users/10/event_series/denied-series/events": [event_item("801")],
            "/users/10/event_series/video-denied/events": [event_item("803")],
            "/users/10/event_series/total-series/events": [event_item("801"), event_item("802")],
            "/users/10/event_series/unsafe-series/events": [event_item("801")],
            "/users/10/event_series/stable-series/events": [event_item("801")],
        },
        videos={
            "/users/10/live_events/801/videos": video_items("71"),
            "/users/10/live_events/802/videos": video_items("72"),
            "/users/10/live_events/803/videos": video_items("73"),
        },
        status_overrides={
            "/users/10/event_series/denied-series/events": 403,
            "/users/10/live_events/803/videos": 403,
        },
        total_offsets={"/users/10/event_series/partial-series/events": 1},
    )
    with series_server(fixture) as server, ExitStack() as cleanup:
        app, database, operator, auth = build_workspace(
            tmp_path, monkeypatch, simulation=f"http://127.0.0.1:{server.server_port}")
        close_extensions(cleanup, app)
        for source_id in ("801", "802", "803"):
            add_event_mapping(database, source_id)
        client = app.test_client()

        response = client.post(DISCOVER, headers=auth, json={})
        assert response.status_code == 200, response.get_data(as_text=True)
        result = response.get_json()
        assert result["discovery"]["state"] == "available"
        states = {item["source_id"]: item for item in result["series"]}
        discovered = {item["source_id"]: item for item in result["discovered"]}

        for source_id in ("partial-series", "denied-series", "video-denied", "total-series"):
            assert states[source_id]["state"] == "source membership incomplete"
            assert states[source_id]["target"] is None
            assert discovered[source_id]["membership_complete"] is False
        assert "will not create a partial series" in states["partial-series"]["detail"]
        assert "partial or could not be read" in " ".join(discovered["partial-series"]["issues"])
        assert any("HTTP 403" in issue for issue in discovered["denied-series"]["issues"])
        assert any("Event 803" in issue and "HTTP 403" in issue
                   for issue in discovered["video-denied"]["issues"])
        assert any("reported 3 member events" in issue
                   for issue in discovered["total-series"]["issues"])
        assert discovered["partial-series"]["event_ids"] == ["801", "802"]

        for source_id in ("unsafe-series", "stable-series"):
            assert discovered[source_id]["membership_complete"] is True
            assert states[source_id]["state"] == "mapped"
            assert states[source_id]["target"]
        assert not any("evil.example" in path for path, _, _ in fixture.requests)
        assert any(path == "/users/10/event_series/unsafe-series/events"
                   for path, _, _ in fixture.requests)
        with sqlite3.connect(database) as con:
            pages = con.execute("SELECT settings FROM live_series_page").fetchall()
            stable_definition = con.execute(
                "SELECT definition FROM vimeo_event_series_cutover WHERE source_id='stable-series'"
            ).fetchone()[0]
        assert len(pages) == 2

        stable_target = states["stable-series"]["target"]
        fixture.status_overrides["/users/10/event_series/stable-series/events"] = 403
        refreshed = client.post(DISCOVER, headers=auth, json={}).get_json()
        refreshed_states = {item["source_id"]: item for item in refreshed["series"]}
        refreshed_items = {item["source_id"]: item for item in refreshed["discovered"]}
        assert refreshed["discovery"]["state"] == "available"
        assert refreshed_items["stable-series"]["membership_complete"] is False
        assert refreshed_states["stable-series"]["state"] == "mapped"
        assert refreshed_states["stable-series"]["target"] == stable_target
        with sqlite3.connect(database) as con:
            assert con.execute(
                "SELECT definition FROM vimeo_event_series_cutover WHERE source_id='stable-series'"
            ).fetchone()[0] == stable_definition
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 2


def test_discover_truncation_and_invalid_members_mark_incomplete(tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture(
        series=[
            series_item("long-series", "Long Series"),
            series_item("bad-identities", "Bad Identities"),
            series_item("video-duplicate", "Duplicate Videos"),
        ],
        events={
            "/users/10/event_series/long-series/events": [
                event_item("801"), event_item("802"), event_item("803")],
            "/users/10/event_series/bad-identities/events": [
                event_item("801"),
                event_item("801"),
                {"uri": "/live_events/not-a-number"},
                "junk",
                {"uri": "/users/99/live_events/804"},
            ],
            "/users/10/event_series/video-duplicate/events": [event_item("804")],
        },
        videos={
            "/users/10/live_events/801/videos": video_items("71"),
            "/users/10/live_events/802/videos": video_items("72", "73"),
            "/users/10/live_events/803/videos": video_items("74"),
            "/users/10/live_events/804/videos": [
                {"uri": "/videos/73"}, {"uri": "/videos/73"}, {"uri": "/videos/bad"}],
        },
    )
    with series_server(fixture) as server:
        source = Source(f"http://127.0.0.1:{server.server_port}")
        full = vimeo_event_series.discover(source, ACCOUNT, max_events=10, max_videos=10)
        assert full["state"] == "available"
        assert full["truncated"] is False
        assert len(full["document"]["series"]) == 3
        assert len(list(vimeo_event_series.definitions(full["document"], ACCOUNT))) == 3
        full_items = {item["source_id"]: item for item in full["series"]}
        full_entries = {item["source_id"]: item for item in full["document"]["series"]}

        assert full_entries["long-series"]["membership_complete"] is True
        assert full_entries["long-series"]["event_ids"] == ["801", "802", "803"]
        assert [event["video_ids"] for event in full_items["long-series"]["events"]] == [
            ["71"], ["72", "73"], ["74"]]

        bad = full_items["bad-identities"]
        assert full_entries["bad-identities"]["membership_complete"] is False
        assert full_entries["bad-identities"]["event_ids"] == ["801"]
        joined = " ".join(bad["issues"])
        assert "duplicate member event 801" in joined
        assert "no recognized Vimeo event ID" in joined
        assert "unsupported member event record" in joined

        duplicate = full_items["video-duplicate"]
        assert full_entries["video-duplicate"]["membership_complete"] is False
        assert duplicate["events"][0]["video_ids"] == ["73"]
        joined = " ".join(duplicate["issues"])
        assert "duplicate member video 73" in joined
        assert "no recognized Vimeo video ID" in joined

        capped_events = vimeo_event_series.discover(
            source, ACCOUNT, max_events=2, max_videos=10)
        long_events = next(item for item in capped_events["series"]
                           if item["source_id"] == "long-series")
        assert long_events["membership_complete"] is False
        assert long_events["event_ids"] == ["801", "802"]
        assert any("more than 2 member events" in issue for issue in long_events["issues"])

        capped_videos = vimeo_event_series.discover(
            source, ACCOUNT, max_events=10, max_videos=1)
        long_videos = next(item for item in capped_videos["series"]
                           if item["source_id"] == "long-series")
        assert long_videos["membership_complete"] is False
        assert long_videos["events"][1]["video_ids"] == ["72"]
        assert any("Event 802" in issue and "more than 1 member videos" in issue
                   for issue in long_videos["issues"])

        capped = vimeo_event_series.discover(source, ACCOUNT, max_series=1)
        assert capped["state"] == "available"
        assert capped["truncated"] is True
        assert capped["series_count"] == 1
        assert any("more than 1 Event Series" in issue for issue in capped["issues"])
        assert capped["series"][0]["membership_complete"] is False
        assert capped["document"]["series"][0]["membership_complete"] is False


def test_discovery_top_level_errors_return_unavailable_and_preserve_operator_json(
        tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture()
    with series_server(fixture) as server, ExitStack() as cleanup:
        app, database, operator, auth = build_workspace(
            tmp_path, monkeypatch, simulation=f"http://127.0.0.1:{server.server_port}")
        close_extensions(cleanup, app)
        add_event_mapping(database, "801")
        client = app.test_client()
        manual = inventory([entry("manual-series", title="Operator Series", event_ids=["801"])])
        imported = client.post("/api/migration/event-series", headers=auth, json=manual)
        assert imported.status_code == 200, imported.get_data(as_text=True)
        initial = {item["source_id"]: item for item in imported.get_json()["series"]}
        assert initial["manual-series"]["state"] == "mapped"
        manual_target = initial["manual-series"]["target"]
        with sqlite3.connect(database) as con:
            manual_definition = con.execute(
                "SELECT definition FROM vimeo_event_series_cutover WHERE source_id='manual-series'"
            ).fetchone()[0]

        for status in (401, 403, 429, 410):
            fixture.status_overrides = {ACCOUNT + "/event_series": status}
            fixture.requests.clear()
            response = client.post(DISCOVER, headers=auth, json={})
            assert response.status_code == 200, response.get_data(as_text=True)
            payload = response.get_json()
            assert payload["discovery"]["state"] == "unavailable"
            assert payload["discovery"]["http_status"] == status
            assert f"HTTP {status}" in payload["discovery"]["detail"]
            assert "operator-supplied Event Series JSON inventory" in payload["discovery"]["detail"]
            current = {item["source_id"]: item for item in payload["series"]}
            assert current["manual-series"]["state"] == "mapped"
            assert current["manual-series"]["target"] == manual_target
            if status == 429:
                assert len(fixture.requests) == 3
                assert "rate-limited" in payload["discovery"]["detail"]
            else:
                assert len(fixture.requests) == 1
            with sqlite3.connect(database) as con:
                assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 1
                assert con.execute(
                    "SELECT definition FROM vimeo_event_series_cutover WHERE source_id='manual-series'"
                ).fetchone()[0] == manual_definition

        add_event_mapping(database, "802")
        manual_two = inventory([
            entry("manual-series", title="Operator Series", event_ids=["801"]),
            entry("manual-two", title="Second Operator Series", event_ids=["802"]),
        ])
        fallback = client.post("/api/migration/event-series", headers=auth, json=manual_two)
        assert fallback.status_code == 200, fallback.get_data(as_text=True)
        fallback_series = {item["source_id"]: item for item in fallback.get_json()["series"]}
        assert fallback_series["manual-series"]["state"] == "mapped"
        assert fallback_series["manual-two"]["state"] == "mapped"
        assert fallback.get_json()["boundary"] == BOUNDARY
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 2

        fixture.status_overrides = {ACCOUNT + "/event_series": 404}
        fixture.requests.clear()
        missing = client.post(DISCOVER, headers=auth, json={})
        assert missing.status_code == 200, missing.get_data(as_text=True)
        assert missing.get_json()["discovery"]["state"] == "unavailable"
        assert missing.get_json()["discovery"]["http_status"] == 404
        assert "HTTP 404" in missing.get_json()["discovery"]["detail"]
        assert len(fixture.requests) == 1
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 2

        fixture.status_overrides = {}
        fixture.series = []
        fixture.next_overrides = {ACCOUNT + "/event_series": "/users/11/event_series?page=2"}
        malformed = client.post(DISCOVER, headers=auth, json={})
        assert malformed.status_code == 200, malformed.get_data(as_text=True)
        assert malformed.get_json()["discovery"]["state"] == "unavailable"
        assert "incomplete or invalid Event Series listing" in malformed.get_json()["discovery"]["detail"]
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 2


def test_discovery_continues_after_member_403_and_aborts_on_global_errors(
        tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture(
        series=[series_item("alpha", "Alpha Series"), series_item("beta", "Beta Series")],
        events={
            "/users/10/event_series/alpha/events": [event_item("801")],
            "/users/10/event_series/beta/events": [event_item("802")],
        },
        videos={
            "/users/10/live_events/801/videos": video_items("71"),
            "/users/10/live_events/802/videos": video_items("72"),
        },
        status_overrides={"/users/10/event_series/alpha/events": 403},
    )
    with series_server(fixture) as server, ExitStack() as cleanup:
        app, database, operator, auth = build_workspace(
            tmp_path, monkeypatch, simulation=f"http://127.0.0.1:{server.server_port}")
        close_extensions(cleanup, app)
        for source_id in ("801", "802"):
            add_event_mapping(database, source_id)
        client = app.test_client()

        first = client.post(DISCOVER, headers=auth, json={})
        assert first.status_code == 200, first.get_data(as_text=True)
        first_payload = first.get_json()
        assert first_payload["discovery"]["state"] == "available"
        first_states = {item["source_id"]: item for item in first_payload["series"]}
        assert first_states["alpha"]["state"] == "source membership incomplete"
        assert first_states["alpha"]["target"] is None
        assert first_states["beta"]["state"] == "mapped"
        assert first_states["beta"]["target"]
        with sqlite3.connect(database) as con:
            before_rows = con.execute(
                "SELECT source_id, definition, series FROM vimeo_event_series_cutover ORDER BY source_id"
            ).fetchall()
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 1

        for status in (401, 429, 410):
            fixture.status_overrides = {"/users/10/event_series/beta/events": status}
            fixture.requests.clear()
            response = client.post(DISCOVER, headers=auth, json={})
            assert response.status_code == 200, response.get_data(as_text=True)
            payload = response.get_json()
            assert payload["discovery"]["state"] == "unavailable"
            assert payload["discovery"]["http_status"] == status
            assert f"HTTP {status}" in payload["discovery"]["detail"]
            beta_calls = [path for path, _, _ in fixture.requests
                          if path == "/users/10/event_series/beta/events"]
            assert len(beta_calls) == (3 if status == 429 else 1)
            states = {item["source_id"]: item for item in payload["series"]}
            assert states["alpha"]["state"] == "source membership incomplete"
            assert states["beta"]["state"] == "mapped"
            with sqlite3.connect(database) as con:
                assert con.execute(
                    "SELECT source_id, definition, series FROM vimeo_event_series_cutover "
                    "ORDER BY source_id").fetchall() == before_rows
                assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 1


def test_discovery_empty_keeps_operator_inventory_and_coexists(tmp_path, monkeypatch):
    fixture = VimeoSeriesFixture()
    with series_server(fixture) as server, ExitStack() as cleanup:
        app, database, operator, auth = build_workspace(
            tmp_path, monkeypatch, simulation=f"http://127.0.0.1:{server.server_port}")
        close_extensions(cleanup, app)
        add_event_mapping(database, "801")
        client = app.test_client()
        manual = inventory([entry("manual-series", title="Operator Series", event_ids=["801"])])
        imported = client.post("/api/migration/event-series", headers=auth, json=manual)
        assert imported.status_code == 200, imported.get_data(as_text=True)
        manual_target = imported.get_json()["series"][0]["target"]

        empty = client.post(DISCOVER, headers=auth, json={})
        assert empty.status_code == 200, empty.get_data(as_text=True)
        empty_payload = empty.get_json()
        assert empty_payload["discovery"]["state"] == "empty"
        assert empty_payload["discovery"]["http_status"] == 200
        assert "no Event Series" in empty_payload["discovery"]["detail"]
        assert "operator-supplied Event Series JSON inventory" in empty_payload["discovery"]["detail"]
        assert empty_payload["series"][0]["state"] == "mapped"
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 1

        fixture.series = [series_item("discovered-series", "Discovered Program")]
        fixture.events = {
            "/users/10/event_series/discovered-series/events": [event_item("801")]}
        fixture.videos = {"/users/10/live_events/801/videos": video_items("71")}
        discovered = client.post(DISCOVER, headers=auth, json={})
        assert discovered.status_code == 200, discovered.get_data(as_text=True)
        payload = discovered.get_json()
        assert payload["discovery"]["state"] == "available"
        states = {item["source_id"]: item for item in payload["series"]}
        assert states["manual-series"]["state"] == "mapped"
        assert states["manual-series"]["target"] == manual_target
        assert states["discovered-series"]["state"] == "mapped"
        assert states["discovered-series"]["target"] != manual_target
        with sqlite3.connect(database) as con:
            assert con.execute("SELECT COUNT(*) FROM live_series_page").fetchone()[0] == 2


def test_discovery_endpoint_validation_and_status_boundary(tmp_path, monkeypatch):
    app, database, operator, auth = build_workspace(tmp_path, monkeypatch)
    with ExitStack() as cleanup:
        close_extensions(cleanup, app)
        client = app.test_client()
        assert client.post(DISCOVER, json={}).status_code == 403

        migration = tmp_path / "workspace-vimeo" / "migration.json"
        saved = migration.read_text(encoding="utf-8")
        migration.unlink()
        no_account = client.post(DISCOVER, headers=auth, json={})
        assert no_account.status_code == 409
        assert "Run the Vimeo inventory" in no_account.get_data(as_text=True)
        migration.write_text(saved, encoding="utf-8")

        assert "Provide an Event Series discovery request" in client.post(
            DISCOVER, headers=auth, json=[]).get_data(as_text=True)
        invalid_token = client.post(DISCOVER, headers=auth, json={"token": 5})
        assert invalid_token.status_code == 400
        assert "Enter a Vimeo token as text" in invalid_token.get_data(as_text=True)

        monkeypatch.delenv("VIMEO_ACCESS_TOKEN", raising=False)
        missing_token = client.post(DISCOVER, headers=auth, json={})
        assert missing_token.status_code == 400
        assert "Supply the account owner" in missing_token.get_data(as_text=True)
        assert "Vimeo token" in missing_token.get_data(as_text=True)

        status = client.get("/api/migration", headers=auth).get_json()
        assert status["event_series_boundary"] == BOUNDARY
