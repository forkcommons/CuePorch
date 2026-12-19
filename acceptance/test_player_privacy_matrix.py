"""Verify combined player controls, privacy modes, and review-link recommendations."""

from contextlib import ExitStack
from io import BytesIO
from html import unescape
import json
import re
import sqlite3
from uuid import uuid4

import pytest

from institution import create_app
from installed_versions import generate_replacement


ORIGIN = "https://watch.example.test"
IFRAME = {"Sec-Fetch-Dest": "iframe"}


class Site:
    def __init__(self, app, headers=None):
        self.raw = app.test_client()
        self.headers = headers or {}

    def open(self, method, path, headers=None, **kwargs):
        merged = {**self.headers, **(headers or {})}
        if merged:
            kwargs["headers"] = merged
        return self.raw.open(path, method=method, base_url=ORIGIN, **kwargs)

    def get(self, path, **kwargs):
        return self.open("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.open("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.open("PUT", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.open("DELETE", path, **kwargs)


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    monkeypatch.setattr("institution.review_push.start", lambda *args, **kwargs: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        '{"institution":"station","schema":1,"works":[]}', encoding="utf-8"
    )
    database = tmp_path / "station.sqlite"
    token = "p" * 40
    app = create_app(root, database, token, "station")
    clip = generate_replacement(tmp_path / "clip.mp4", width=160, seconds=8)
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        yield {
            "app": app,
            "database": database,
            "token": token,
            "clip": clip,
            "anonymous": Site(app),
            "operator": Site(app, {"Authorization": "Bearer " + token}),
        }


def upload(site, title, **privacy_overrides):
    privacy = {
        "visibility": "public",
        "embed": "anywhere",
        "domains": [],
        "download": False,
    } | privacy_overrides
    with site["clip"].open("rb") as source:
        response = site["operator"].post(
            "/api/library/uploads",
            data={
                "file": (source, title + ".mp4"),
                "upload_id": str(uuid4()),
                "privacy": json.dumps(privacy),
            },
        )
    assert response.status_code == 201, response.get_data(as_text=True)
    return response.json["id"]


def set_privacy(site, uid, **overrides):
    body = {
        "visibility": "public",
        "embed": "anywhere",
        "domains": [],
        "download": False,
    } | overrides
    response = site["operator"].put(f"/api/library/work/{uid}/privacy", json=body)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def save_appearance(site, uid, surface="watch", **overrides):
    url = f"/api/library/work/{uid}/appearance/{surface}"
    settings = site["operator"].get(url).json["settings"]
    response = site["operator"].put(url, json=settings | overrides)
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json["settings"]


def save_presentation(site, uid, cards, ending):
    url = f"/api/library/work/{uid}/presentation"
    current = site["operator"].get(url).json
    response = site["operator"].put(
        url,
        json={
            "version": current["version"],
            "previous": current["settings"],
            "cards": cards,
            "ending": ending,
        },
    )
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.json


def video_tag(html):
    match = re.search(r"<video\b[^>]*>", html, re.S)
    assert match, html[:500]
    return match.group(0)


def end_screen(html, mode=None):
    match = re.search(
        r'<section class="video-end-screen"[^>]*>.*?</section>', html, re.S
    )
    if not match:
        return None
    block = match.group(0)
    if mode is not None:
        assert f'data-ending="{mode}"' in block, block
    return block


def test_privacy_modes_embeds_and_discovery_matrix(site):
    anon = site["anonymous"]
    uid = upload(site, "Privacy matrix", download=True)
    watch = f"/watch/work/{uid}"
    embed = f"/embed/work/{uid}"

    response = anon.get(watch)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "<video" in html
    assert 'type="application/json+oembed"' in html
    assert f'<link rel="canonical" href="{ORIGIN}{watch}">' in html
    assert f'<meta property="og:video" content="{ORIGIN}{embed}">' in html
    assert response.headers.get("X-Robots-Tag") is None
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert 'controlslist="nodownload"' not in video_tag(html)
    assert "Download video" in html

    assert anon.get(embed).status_code == 404
    response = anon.get(embed, headers=IFRAME)
    assert response.status_code == 200
    embedded = response.get_data(as_text=True)
    assert "<video" in embedded
    assert 'type="application/json+oembed"' not in embedded
    assert response.headers.get("X-Robots-Tag") == "noindex, nofollow"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors *"
    assert 'rel="canonical"' not in embedded
    assert "Download video" in embedded

    shared = set_privacy(
        site, uid, visibility="unlisted", embed="anywhere", download=False
    )
    assert shared["watch"].startswith(watch + "?key=")
    assert shared["embed_url"].startswith(embed + "?key=")
    key = shared["watch"].split("key=", 1)[1]
    assert anon.get(watch).status_code == 404
    response = anon.get(watch, query_string={"key": key})
    assert response.status_code == 200
    unlisted = response.get_data(as_text=True)
    assert "<video" in unlisted
    assert 'type="application/json+oembed"' not in unlisted
    assert response.headers.get("X-Robots-Tag") == "noindex, nofollow"
    assert 'rel="canonical"' not in unlisted
    assert 'controlslist="nodownload"' in video_tag(unlisted)
    assert "Download video" not in unlisted
    assert "data-save-toggle" not in unlisted
    assert "data-share-open" not in unlisted
    assert anon.get(embed, headers=IFRAME).status_code == 404
    assert anon.get(embed, query_string={"key": key}, headers=IFRAME).status_code == 200

    set_privacy(
        site, uid, visibility="password", embed="anywhere", password="matrix-passphrase"
    )
    response = anon.get(watch)
    assert response.status_code == 200
    locked = response.get_data(as_text=True)
    assert 'name="password"' in locked
    assert "Video password" in locked
    assert "<video" not in locked
    assert 'type="application/json+oembed"' not in locked
    assert response.headers.get("X-Robots-Tag") == "noindex, nofollow"
    response = anon.post(watch, data={"password": "wrong"})
    assert response.status_code == 401
    wrong = response.get_data(as_text=True)
    assert 'role="alert"' in wrong and "The password did not match." in wrong
    assert "<video" not in wrong
    response = anon.post(watch, data={"password": "matrix-passphrase"})
    assert response.status_code == 200
    unlocked = response.get_data(as_text=True)
    assert "<video" in unlocked
    assert 'type="application/json+oembed"' not in unlocked
    assert response.headers.get("X-Robots-Tag") == "noindex, nofollow"

    set_privacy(
        site,
        uid,
        visibility="password",
        embed="domains",
        domains=["venue.example"],
        password="matrix-passphrase",
    )
    venue = {"Sec-Fetch-Dest": "iframe", "Referer": "https://venue.example/program"}
    assert anon.get(embed, headers=IFRAME).status_code == 403
    assert anon.get(
        embed, headers={"Sec-Fetch-Dest": "iframe", "Referer": "https://elsewhere.example/"}
    ).status_code == 403
    response = anon.get(embed, headers=venue)
    assert response.status_code == 200
    locked_embed = response.get_data(as_text=True)
    assert "<video" not in locked_embed
    assert "https://venue.example:*" in response.headers["Content-Security-Policy"]
    frame = re.search(r'name="frame" value="([^"]+)"', locked_embed)
    assert frame, locked_embed[:500]
    frame_token = unescape(frame.group(1))
    assert anon.post(
        embed, headers=venue, data={"password": "matrix-passphrase", "frame": "bad"}
    ).status_code == 403
    response = anon.post(
        embed, headers=venue, data={"password": "wrong", "frame": frame_token}
    )
    assert response.status_code == 401
    assert "The password did not match." in response.get_data(as_text=True)
    response = anon.post(
        embed, headers=venue, data={"password": "matrix-passphrase", "frame": frame_token}
    )
    assert response.status_code == 200
    unlocked_embed = response.get_data(as_text=True)
    assert "<video" in unlocked_embed
    assert 'type="application/json+oembed"' not in unlocked_embed
    assert "https://venue.example:*" in response.headers["Content-Security-Policy"]

    set_privacy(site, uid, visibility="public", embed="disabled", download=False)
    response = anon.get(watch)
    assert response.status_code == 200
    public_no_embed = response.get_data(as_text=True)
    assert 'type="application/json+oembed"' not in public_no_embed
    assert f'<link rel="canonical" href="{ORIGIN}{watch}">' in public_no_embed
    assert 'property="og:video"' not in public_no_embed
    assert response.headers.get("X-Robots-Tag") is None
    assert anon.get(embed, headers=IFRAME).status_code == 404

    set_privacy(site, uid, visibility="private")
    assert anon.get(watch).status_code == 404
    assert anon.get(embed, headers=IFRAME).status_code == 404

    set_privacy(site, uid, visibility="embed_only", embed="anywhere")
    assert anon.get(watch).status_code == 404
    assert anon.get(embed).status_code == 404
    response = anon.get(embed, headers=IFRAME)
    assert response.status_code == 200
    embed_only = response.get_data(as_text=True)
    assert "<video" in embed_only
    assert response.headers.get("X-Robots-Tag") == "noindex, nofollow"
    assert 'type="application/json+oembed"' not in embed_only
    rejected = site["operator"].put(
        f"/api/library/work/{uid}/privacy",
        json={
            "visibility": "embed_only",
            "embed": "disabled",
            "domains": [],
            "download": False,
        },
    )
    assert rejected.status_code == 400

    set_privacy(
        site, uid, visibility="public", embed="domains", domains=["venue.example"]
    )
    response = anon.get(watch)
    assert response.status_code == 200
    watch_domains = response.get_data(as_text=True)
    assert 'type="application/json+oembed"' not in watch_domains
    assert f'<link rel="canonical" href="{ORIGIN}{watch}">' in watch_domains
    assert response.headers.get("X-Robots-Tag") is None
    assert anon.get(embed, headers=IFRAME).status_code == 403
    assert anon.get(
        embed, headers={"Sec-Fetch-Dest": "iframe", "Referer": "https://elsewhere.example/"}
    ).status_code == 403
    for referrer in (
        "https://venue.example/program",
        "http://venue.example/program",
        "https://screen.venue.example/program",
    ):
        response = anon.get(embed, headers={"Sec-Fetch-Dest": "iframe", "Referer": referrer})
        assert response.status_code == 200, referrer
        assert "https://venue.example:*" in response.headers["Content-Security-Policy"]
        assert "https://*.venue.example:*" in response.headers["Content-Security-Policy"]


def test_combined_player_controls_and_interactivity(site):
    app = site["app"]
    anon = site["anonymous"]
    viewer = Site(app, {"X-CuePorch-Viewer": "1"})
    staff = Site(app, {"Authorization": "Bearer " + site["token"], "X-CuePorch-Team": "1"})
    publisher = Site(app)
    team = {"X-CuePorch-Team": "1", "Authorization": "Bearer team-session"}
    handle = "local-films"

    invite = staff.post(
        "/api/team/invitations",
        json={"email": "creator@example.invalid", "role": "contributor"},
    )
    assert invite.status_code == 201, invite.get_data(as_text=True)
    code = invite.json["path"].split("#", 1)[1]
    joined = publisher.post(
        "/api/team/join",
        headers=team,
        json={
            "invitation": code,
            "name": "Creator",
            "password": "Fixture strong phrase 92!",
        },
    )
    assert joined.status_code == 201, joined.get_data(as_text=True)
    profile = publisher.get("/api/team/profile", headers=team).json
    saved = publisher.put(
        "/api/team/profile",
        headers=team,
        json=profile | {"handle": handle, "visible": True},
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)

    signup = viewer.post(
        "/api/viewer/signup",
        json={
            "name": "Target viewer",
            "email": "target@example.test",
            "password": "Fixture strong phrase 92!",
        },
    )
    assert signup.status_code == 201, signup.get_data(as_text=True)
    assert viewer.put("/api/viewer/preferences", json={"mode": "all"}).status_code == 200

    with site["clip"].open("rb") as source:
        uploaded = publisher.post(
            "/api/team/uploads",
            headers=team,
            data={"file": (source, "Main program.mp4"), "upload_id": str(uuid4())},
        )
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    main = uploaded.json["id"]
    a_public = upload(site, "Public extra")
    b_mature = upload(site, "Mature extra")
    with site["clip"].open("rb") as source:
        uploaded = publisher.post(
            "/api/team/uploads",
            headers=team,
            data={"file": (source, "Creator extra.mp4"), "upload_id": str(uuid4())},
        )
    assert uploaded.status_code == 201, uploaded.get_data(as_text=True)
    c_publisher = uploaded.json["id"]
    d_unlisted = upload(site, "Unlisted extra", visibility="unlisted")
    set_privacy(site, main, visibility="public", embed="anywhere", download=True)
    set_privacy(site, c_publisher, visibility="public", embed="anywhere")

    details_url = f"/api/library/work/{b_mature}/details"
    details = site["operator"].get(details_url).json
    saved = site["operator"].put(
        details_url, json=details | {"rating": "mature", "content": ["language"]}
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)

    languages = site["operator"].get(f"/api/library/work/{main}/languages").json
    caption = site["operator"].post(
        f"/api/library/work/{main}/languages",
        data={
            "version": languages["version"],
            "language": "en",
            "kind": "captions",
            "track": (
                BytesIO(b"WEBVTT\n\n00:00:00.500 --> 00:00:01.500\nOpening line\n"),
                "track.vtt",
            ),
        },
    )
    assert caption.status_code == 200, caption.get_data(as_text=True)
    chapters = site["operator"].get(f"/api/library/work/{main}/chapters").json
    saved = site["operator"].put(
        f"/api/library/work/{main}/chapters",
        json={
            "version": chapters["version"],
            "revision": chapters["revision"],
            "chapters": [
                {"title": "Opening", "timecode": 0},
                {"title": "Second part", "timecode": 6},
            ],
        },
    )
    assert saved.status_code == 200, saved.get_data(as_text=True)
    save_appearance(site, main, "watch")

    endpoint = f"/api/library/work/{main}/presentation"
    options = site["operator"].get(endpoint).json
    public_ids = {item["id"] for item in options["public_videos"]}
    assert {a_public, b_mature, c_publisher} <= public_ids
    assert d_unlisted not in public_ids and main not in public_ids

    save_presentation(
        site,
        main,
        cards=[
            {
                "start": 0,
                "title": "Opening card",
                "text": "Pause and reflect",
                "link": "https://example.test/next",
            }
        ],
        ending={
            "mode": "action",
            "link": "https://example.test/resources",
            "label": "Open resources",
            "title": "Keep exploring",
            "text": "Find related programs.",
        },
    )
    watch = f"/watch/work/{main}"
    html = anon.get(watch).get_data(as_text=True)
    card = re.search(r'<aside class="video-timed-card"[^>]*>.*?</aside>', html, re.S)
    assert card, html[:500]
    assert 'data-start="0"' in card.group(0) and 'data-end="6"' in card.group(0)
    assert "Opening card" in card.group(0)
    assert "Pause and reflect" in card.group(0)
    assert "https://example.test/next" in card.group(0)
    ending = end_screen(html, "action")
    assert "Keep exploring" in ending
    assert "Open resources" in ending
    assert "https://example.test/resources" in ending
    assert f'data-follow-creator="{handle}"' in html
    assert "data-save-toggle" in html
    assert "data-like-toggle" in html
    assert "data-collect-open" in html
    assert 'data-share-open="shareDialog"' in html
    assert "data-archive-transcript" in html
    assert "data-chapter-menu" in html
    assert 'data-control="captions"' in html
    assert "<track" in html
    assert "data-watch-comments" in html
    assert f'data-watch-report="{main}"' in html
    assert "Download video" in html

    save_presentation(site, main, cards=[], ending={"mode": "share"})
    html = anon.get(watch).get_data(as_text=True)
    shared = end_screen(html, "share")
    assert f'data-share="/watch/work/{main}"' in shared
    assert "data-copy-share" in shared and "data-email-share" in shared
    save_appearance(site, main, "watch", share=False)
    html = anon.get(watch).get_data(as_text=True)
    assert end_screen(html) is None
    assert "data-share-open" not in html
    save_appearance(site, main, "watch", share=True)
    assert end_screen(anon.get(watch).get_data(as_text=True), "share")

    save_presentation(
        site,
        main,
        cards=[],
        ending={"mode": "more", "videos": [a_public, b_mature, c_publisher]},
    )
    html = anon.get(watch).get_data(as_text=True)
    more = end_screen(html, "more")
    for candidate in (a_public, b_mature, c_publisher):
        assert f'href="/watch/work/{candidate}"' in more
    assert f'href="/watch/work/{d_unlisted}"' not in html
    embedded_more = anon.get(f"/embed/work/{main}", headers=IFRAME)
    assert embedded_more.status_code == 200, embedded_more.get_data(as_text=True)
    assert 'data-ending="more"' in embedded_more.get_data(as_text=True)
    assert embedded_more.headers["Cache-Control"] == "private, no-store"

    assert viewer.put("/api/viewer/preferences", json={"mode": "hide_mature"}).status_code == 200
    html = viewer.get(watch).get_data(as_text=True)
    more = end_screen(html, "more")
    assert f'href="/watch/work/{a_public}"' in more
    assert f'href="/watch/work/{b_mature}"' not in more
    assert f'href="/watch/work/{c_publisher}"' in more

    followed = viewer.put(f"/api/viewer/follow/{handle}", json={})
    assert followed.status_code == 200 and followed.json["following"] is True
    blocks = publisher.get("/api/team/profile/blocks", headers=team).json["items"]
    target = next(item["id"] for item in blocks if item["name"] == "Target viewer")
    blocked = publisher.put(f"/api/team/profile/blocks/{target}", headers=team, json={})
    assert blocked.status_code == 200 and blocked.json == {"blocked": True}
    html = viewer.get(watch).get_data(as_text=True)
    more = end_screen(html, "more")
    assert f'href="/watch/work/{a_public}"' in more
    assert f'href="/watch/work/{b_mature}"' not in more
    assert f'href="/watch/work/{c_publisher}"' not in more

    save_presentation(site, main, cards=[], ending={"mode": "more", "videos": [b_mature]})
    html = viewer.get(watch).get_data(as_text=True)
    assert end_screen(html, "empty")
    assert f'href="/watch/work/{b_mature}"' not in html

    assert anon.get(f"/watch/work/{b_mature}?show_content=1").status_code == 200
    notice = viewer.get(f"/watch/work/{b_mature}")
    assert notice.status_code == 200
    notice_html = notice.get_data(as_text=True)
    assert "This video is hidden by your viewing preferences." in notice_html
    assert "<video" not in notice_html
    assert "show_content=1" in notice_html
    allowed = viewer.get(f"/watch/work/{b_mature}?show_content=1")
    assert allowed.status_code == 200 and "<video" in allowed.get_data(as_text=True)

    save_presentation(site, main, cards=[], ending={"mode": "loop"})
    html = anon.get(watch).get_data(as_text=True)
    assert re.search(r"\bloop\b", video_tag(html))
    assert end_screen(html) is None

    save_presentation(
        site,
        main,
        cards=[
            {
                "start": 0,
                "title": "Opening card",
                "text": "Pause and reflect",
                "link": "https://example.test/next",
            }
        ],
        ending={
            "mode": "action",
            "link": "https://example.test/resources",
            "label": "Open resources",
            "title": "Keep exploring",
            "text": "Find related programs.",
        },
    )
    save_appearance(site, main, "watch", hide_engagement=True)
    html = anon.get(watch).get_data(as_text=True)
    tag = video_tag(html)
    assert 'controlslist="nodownload"' in tag
    assert "<track" in html
    assert 'data-control="captions"' in html
    assert 'data-control="play"' in html
    for marker in (
        'class="video-timed-card"',
        "data-ending=",
        "data-follow-creator",
        "data-save-toggle",
        "data-like-toggle",
        "data-collect-open",
        "data-share-open",
        "data-share-dialog",
        "data-archive-transcript",
        "data-chapter-menu",
        "data-watch-comments",
        "data-watch-report",
        "data-audio-download",
        "Download video",
    ):
        assert marker not in html, marker

    save_appearance(site, main, "embed", hide_engagement=True)
    set_privacy(
        site,
        main,
        visibility="public",
        embed="domains",
        domains=["venue.example"],
        download=True,
    )
    response = anon.get(
        f"/embed/work/{main}",
        headers={"Sec-Fetch-Dest": "iframe", "Referer": "https://venue.example/page"},
    )
    assert response.status_code == 200
    embed_html = response.get_data(as_text=True)
    assert "<video" in embed_html
    assert 'controlslist="nodownload"' in video_tag(embed_html)
    assert 'data-control="captions"' in embed_html
    assert "<track" in embed_html
    assert 'class="video-timed-card"' not in embed_html
    assert "data-ending=" not in embed_html
    assert "data-share-open" not in embed_html
    assert "Download video" not in embed_html


def test_review_link_recommendations_respect_privacy(site):
    anon = site["anonymous"]
    reviewed = upload(site, "Review target")
    eligible_a = upload(site, "Eligible alpha")
    eligible_b = upload(site, "Eligible beta")
    private = upload(site, "Private candidate", visibility="private")
    unlisted = upload(site, "Unlisted candidate", visibility="unlisted")
    password = upload(
        site,
        "Password candidate",
        visibility="password",
        password="candidate-passphrase",
    )
    embed_only = upload(site, "Embed only candidate", visibility="embed_only")
    protected = upload(site, "Protected candidate")
    with sqlite3.connect(site["database"]) as db:
        for uid, title, public_record in (
            (eligible_a, "Eligible alpha", 0),
            (eligible_b, "Eligible beta", 0),
            (private, "Private candidate", 0),
            (unlisted, "Unlisted candidate", 0),
            (password, "Password candidate", 0),
            (embed_only, "Embed only candidate", 0),
            (protected, "Protected candidate", 1),
        ):
            db.execute(
                """INSERT OR REPLACE INTO route
                   (kind,slug,destination,description,public_record,current_action)
                   VALUES('work',?,?,?,?,NULL)""",
                (uid, "/watch/work/" + uid, title, public_record),
            )

    created = site["operator"].post(
        f"/api/library/work/{reviewed}/review-links",
        json={
            "name": "Matrix review",
            "password": "review-passphrase",
            "allow_comment": True,
            "show_other_videos": True,
        },
    )
    assert created.status_code == 201, created.get_data(as_text=True)
    link = created.json
    path = link["path"]
    page = anon.get(path)
    assert page.status_code == 200
    locked = page.get_data(as_text=True)
    assert 'name="password"' in locked
    assert page.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert page.headers["Cache-Control"] == "private, no-store"
    wrong = anon.post(path + "/unlock", data={"password": "wrong"})
    assert wrong.status_code == 403
    assert "That password did not open the review." in wrong.get_data(as_text=True)
    unlocked = anon.post(path + "/unlock", data={"password": "review-passphrase"})
    assert unlocked.status_code == 303
    page = anon.get(unlocked.headers["Location"])
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'id="reviewRecommendations"' in html
    for uid in (eligible_a, eligible_b):
        assert f'href="/watch/work/{uid}"' in html
    for uid in (reviewed, private, unlisted, password, embed_only, protected):
        assert f'href="/watch/work/{uid}"' not in html
    assert page.headers["X-Robots-Tag"] == "noindex, nofollow"
    assert page.headers["Cache-Control"] == "private, no-store"

    links = site["operator"].get(f"/api/library/work/{reviewed}/review-links").json
    current = next(item for item in links if item["id"] == link["id"])
    updated = site["operator"].put(
        f"/api/library/work/{reviewed}/review-links/{link['id']}",
        json={
            "name": current["name"],
            "expires": current["expires"],
            "allow_download": bool(current["allow_download"]),
            "allow_versions": bool(current["allow_versions"]),
            "allow_comment": current["allow_comment"],
            "allow_status": current["allow_status"],
            "allow_resolved": current["allow_resolved"],
            "dark": current["dark"],
            "show_other_videos": False,
            "logo": current["logo"],
        },
    )
    assert updated.status_code == 200, updated.get_data(as_text=True)
    hidden = anon.get(path).get_data(as_text=True)
    assert 'id="reviewRecommendations"' not in hidden
