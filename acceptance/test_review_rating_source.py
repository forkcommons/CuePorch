"""Run recipient review and dated rating reports against the source service."""

from contextlib import ExitStack, closing
import csv
from datetime import datetime
from io import StringIO
from pathlib import Path
import json
import secrets
import sqlite3
from uuid import uuid4

from playwright.sync_api import sync_playwright
import pytest
import requests
from werkzeug.serving import make_server

from browser import chromium
from installed_ratings import check_ratings
from installed_review_links import check_review_links
from installed_versions import generate_replacement, replace
from institution import create_app
from test_drive_import import QuietHandler, service_worker


@pytest.fixture
def review_station(tmp_path, monkeypatch, record_property):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True)
    (collection / "manifest.json").write_text(json.dumps(dict(schema=1, institution="station", works=[])), encoding="utf8")
    database = tmp_path / "institution.sqlite"
    credential = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + credential}
    app = create_app(collection, database, credential, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        service = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(service))
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(credential)})")
            record_property("browser", page.evaluate("navigator.userAgent"))
            yield f"http://127.0.0.1:{service.server_port}", auth, page, browser, database


def upload(base, auth, source, title):
    with source.open("rb") as file:
        response = requests.post(base + "/api/library/uploads", headers=auth, timeout=25,
                                 files={"file": (title + ".mp4", file, "video/mp4")},
                                 data={"upload_id": uuid4().hex})
    response.raise_for_status()
    return response.json()["id"]


def test_review_recipient_lifecycle(review_station, tmp_path, record_property):
    base, auth, page, _, _ = review_station
    first = generate_replacement(tmp_path / "original.mp4", seconds=4)
    current = generate_replacement(tmp_path / "current.mp4", width=320, seconds=4)
    replacement = generate_replacement(tmp_path / "review-update.mp4", width=192, seconds=4)
    title = "Editorial review fixture"
    uid = upload(base, auth, first, title)
    page.goto(base + "/operator/library")
    page.get_by_role("button", name="Load library").click()
    replace(page, title, current, uid)
    results = check_review_links(page, base, auth, {"work": uid, "title": title}, replacement)
    record_property("review", json.dumps(results))


def test_rating_report_by_content_and_utc_date(review_station, tmp_path, record_property):
    base, auth, page, browser, database = review_station
    clip = generate_replacement(tmp_path / "rating.mp4")
    check_ratings(page, browser, base, auth, clip)
    library = requests.get(base + "/api/library", headers=auth, timeout=10)
    library.raise_for_status()
    [uid] = [work["id"] for work in library.json() if work["title"] == "Rate this video"]
    other = upload(base, auth, clip, "Unrated program")
    # Move the two browser-observed votes to either side of midnight without changing their contents.
    fixtures = (("2026-01-03T23:59:59+00:00", "thumbs"), ("2026-01-04T00:00:00+00:00", "stars"))
    with closing(sqlite3.connect(database)) as connection, connection:
        for timestamp, mode in fixtures:
            update = connection.execute("UPDATE video_rating SET created=? WHERE work=? AND mode=?",
                                        (datetime.fromisoformat(timestamp).timestamp(), uid, mode))
            assert update.rowcount == 1

    report = base + "/api/analytics/rating-report"
    days = {"2026-01-03": ("thumbs", 1, [0, 1]), "2026-01-04": ("stars", 4, [0, 0, 0, 1, 0])}
    for date, (mode, average, scores) in days.items():
        options = {"from": date, "to": date, "videos": [uid]}
        response = requests.post(report, headers=auth, json=options, timeout=10)
        response.raise_for_status()
        assert response.json()["rows"] == [dict(video=uid, title="Rate this video", mode=mode, votes=1,
                                                average=average, scores=scores)]
        csv_report = requests.post(report, params={"format": "csv"}, headers=auth, json=options, timeout=10)
        csv_report.raise_for_status()
        rows = list(csv.DictReader(StringIO(csv_report.text)))
        [video] = [row for row in rows if row["video_id"]]
        assert (video["video_id"], video["video"], video["rating_type"], int(video["votes"]),
                float(video["thumbs_up_rate_or_average_stars"])) == (uid, "Rate this video", mode, 1, average)
        columns = ("thumbs_down", "thumbs_up", "1_star", "2_stars", "3_stars", "4_stars", "5_stars")
        expected = ["0", "1", "", "", "", "", ""] if mode == "thumbs" else ["", "", "0", "0", "0", "1", "0"]
        assert [video[column] for column in columns] == expected
        assert {(row["rating_type"], int(row["votes"])) for row in rows if not row["video_id"]} == {
            (mode, 1), ("stars" if mode == "thumbs" else "thumbs", 0),
        }
    other_report = requests.post(report, headers=auth, json={"from": min(days), "to": max(days), "videos": [other]}, timeout=10)
    other_report.raise_for_status()
    assert other_report.json()["rows"] == []
    record_property("dated_ratings", json.dumps(days))

def test_private_station_package_review(request, tmp_path, monkeypatch, record_property):
    """Retain a cable handoff without requiring CivicCast in the running service."""
    import hashlib
    import os
    import zipfile

    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)
    base, auth, _, browser, _ = request.getfixturevalue("review_station")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "http://127.0.0.1:9")
    station_key = secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_STATION_KEY", station_key)
    supplied = os.environ.get("CUEPORCH_TEST_STATION_PACKAGE")
    package = Path(supplied) if supplied else tmp_path / "cable.zip"
    if not supplied:
        media = generate_replacement(tmp_path / "station.mp4", width=256, seconds=2).read_bytes()
        captions = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nStation review fixture\n"
        manifest = {"profile": "civiccast-cable-file-package-v1", "asset_id": "station-review", "title": "Station review"}
        with zipfile.ZipFile(package, "w") as archive:
            for name, path, data in (("media", "media/episode.mp4", media), ("captions", "captions/episode.vtt", captions)):
                archive.writestr(path, data)
                manifest[name] = dict(path=path, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
            archive.writestr("manifest.json", json.dumps(manifest))
    password = secrets.token_urlsafe(20)
    requests.put(base + "/api/review-defaults", headers=auth, json={
        "auto_create": True, "dark": True, "password": password}, timeout=10).raise_for_status()
    url = base + "/api/station-packages?kind=meeting&public=false"
    content = package.read_bytes()
    headers = {"Content-Type": "application/zip"}
    assert requests.post(url, data=content, headers=headers, timeout=10).status_code == 403
    headers["Authorization"] = "Bearer " + station_key
    first = requests.post(url, data=content, headers=headers, timeout=25)
    assert first.status_code == 202, first.text
    uid = first.json()["work"]
    repeat = requests.post(url, data=content, headers=headers, timeout=25)
    assert repeat.status_code == 202 and repeat.json()["work"] == uid
    links = requests.get(base + "/api/library/work/" + uid + "/review-links", headers=auth, timeout=10)
    links.raise_for_status()
    link, = links.json()
    assert link["password"] and link["dark"]
    visitor = browser.new_page()
    visitor.goto(base + link["path"])
    assert visitor.locator("video").count() == 0
    visitor.get_by_label("Review password").fill(password)
    visitor.get_by_role("button", name="Open review").click()
    video = visitor.locator("video")
    assert video.evaluate("async v => {v.muted=true;await v.play();return v.videoWidth;}") > 0
    track = video.locator("track[kind=captions]").first
    track_url = track.evaluate("t => t.src")
    rendered = visitor.request.get(track_url)
    assert rendered.ok and rendered.text().startswith("WEBVTT") and "-->" in rendered.text()
    record_property("station_package_sha256", hashlib.sha256(content).hexdigest())
    record_property("source_package", "supplied cable package" if supplied else "synthetic cable package")

def test_inherited_review_branding(review_station, tmp_path, monkeypatch, record_property):
    from installed_review_links import check_review_defaults

    base, auth, page, _, _ = review_station
    creator = secrets.token_urlsafe(32)
    monkeypatch.setenv("CUEPORCH_CREATOR_KEY", creator)
    clip = generate_replacement(tmp_path / "review-branding.mp4", width=256)
    title = "Station review branding"
    uid = upload(base, auth, clip, title)
    page.goto(base + "/operator/library")
    page.get_by_role("button", name="Load library").click()
    outcome = check_review_defaults(page, base, auth, {"work": uid, "title": title}, creator, clip)
    direct = upload(base, auth, clip, "Direct library upload")
    links = requests.get(base + "/api/library/work/" + direct + "/review-links", headers=auth, timeout=10)
    links.raise_for_status()
    inherited, = links.json()
    assert inherited["dark"] and inherited["logo"] and inherited["show_other_videos"]
    record_property("inherited_review_defaults", json.dumps(outcome))


def test_status_change_denied_without_allow_status(review_station, tmp_path, record_property):
    base, auth, _, _, _ = review_station
    clip = generate_replacement(tmp_path / "review-status.mp4")
    uid = upload(base, auth, clip, "Review status permission")
    created = requests.post(
        base + "/api/library/work/" + uid + "/review-links",
        headers=auth,
        json={"name": "Status denied", "allow_status": False},
        timeout=10,
    )
    created.raise_for_status()
    link = created.json()
    assert link["allow_status"] is False
    versions = requests.get(base + "/api/library/work/" + uid + "/versions", headers=auth, timeout=10)
    versions.raise_for_status()
    [current] = [version for version in versions.json() if version["current"]]

    reviewer = requests.Session()
    opened = reviewer.get(base + link["path"], timeout=10)
    opened.raise_for_status()
    assert reviewer.cookies.get("cueporch_reviewer")
    feedback = base + link["path"] + "/feedback/" + current["key"]
    before = reviewer.get(feedback, timeout=10)
    before.raise_for_status()
    assert before.json()["permissions"]["allow_status"] is False
    assert before.json()["status"] == "In progress"

    denied = reviewer.put(feedback + "/status", json={"status": "Approved"}, timeout=10)
    assert denied.status_code == 403, denied.text
    after = reviewer.get(feedback, timeout=10)
    after.raise_for_status()
    assert after.json()["status"] == "In progress"
    record_property("status_denial", json.dumps({"link": link["id"], "version": current["key"]}))
