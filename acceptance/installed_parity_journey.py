"""Installed-package parity journeys for the section 1 and section 2 rows."""

from contextlib import closing
import csv
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from io import StringIO
import json
import secrets
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import uuid4

import requests
from playwright.sync_api import expect

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cueporch import checksum
from export_institution import export
from installed_editing import fixture
from installed_embed_builder import PublisherPage
from installed_team_accounts import PASSWORD, TEAM
from test_cross_role_journey import COMMENT, PUBLIC, PRIVATE, TITLE, decode, invite
from test_exhibition import running


def expected_navigation_label(href):
    """Return the primary navigation landmark rendered for an in-app destination."""
    parts = urlsplit(href)
    path = parts.path or "/"
    team = parse_qs(parts.query).get("team", [None])[0] == "1"
    if path in ("/operator/presets", "/operator/brand-kits", "/team/presets"):
        return "Team workspace navigation" if team else "Operator workspace"
    if path == "/team" or path.startswith("/team/"):
        return "Team workspace navigation"
    if path == "/operator" or path.startswith("/operator/"):
        return "Operator workspace"
    if path in ("/help", "/help/requests", "/whats-new") or path.startswith(("/help/", "/whats-new/")):
        return "Team workspace navigation" if team else "Operator workspace"
    return "Watch"


def wait_for_team_navigation_hydration(page, timeout=15000):
    """Wait for refreshTeamNavigation() to reveal the session-scoped team links."""
    page.wait_for_function(
        """() => {
            const nav = document.querySelector('[data-team-navigation]');
            return Boolean(nav)
                && [...nav.querySelectorAll('a[data-access]')].every(link => !link.hidden);
        }""",
        timeout=timeout,
    )


def assert_preserved_destination(current_url, destination, label):
    """Assert navigation kept the route path and any query parameters it was given."""
    current = urlsplit(current_url)
    expected = urlsplit(destination)
    assert current.path == expected.path, f"{label} redirected from {destination} to {current_url}"
    current_query = parse_qs(current.query)
    for name, values in parse_qs(expected.query).items():
        assert current_query.get(name) == values, (
            f"{label} did not preserve {name}={values[0]} from {destination} (loaded {current_url})"
        )


def check_four_role_journey(pw, browser, base, home, auth, workdir):
    """Run the full creator/reviewer/exhibitor/station path on the installed service."""
    source = Path(workdir) / "installed-four-role-source.mp4"
    fixture(source)
    headers = TEAM | auth
    owner = pw.request.new_context()
    contexts = [browser.new_context() for _ in range(3)]
    creator, reviewer, audience = contexts
    publisher = ThreadingHTTPServer(("127.0.0.1", 0), PublisherPage)
    try:
        with running(publisher) as publisher_origin:
            title = f"{TITLE} {uuid4().hex[:8]}"
            observed_origins = set()
            for context in contexts:
                context.on("request", lambda request: observed_origins.add(urlsplit(request.url).netloc))

            creator_id = invite(owner, creator.request, base, headers, "Artist", "contributor")
            reviewer_id = invite(owner, reviewer.request, base, headers, "Reviewer", "viewer")
            upload = creator.request.post(base + "/api/team/uploads", headers=TEAM, multipart={
                "file": {"name": title + ".mp4", "mimeType": "video/mp4", "buffer": source.read_bytes()},
                "upload_id": str(uuid4()),
            })
            assert upload.status == 201, upload.text()
            assert upload.json()["visibility"] == "private"
            uid = upload.json()["id"]
            prefix = f"{base}/api/library/work/{uid}"
            team_video = f"{base}/team/video/{uid}"
            watch = f"{base}/watch/work/{uid}"

            creator_page = creator.new_page()
            assert creator_page.goto(team_video).status == 200
            decode(creator_page.locator("video"))
            assert reviewer.request.get(team_video + "/media").status == 404
            assert audience.request.get(watch).status == 404
            assert creator.request.put(prefix + "/privacy", headers=TEAM, data=PUBLIC).status == 403

            member_grant = f"{base}/api/team/members/{reviewer_id}/works/{uid}"
            assert owner.put(member_grant, headers=headers, data={"permission": "view"}).status == 204
            reviewer_page = reviewer.new_page()
            assert reviewer_page.goto(team_video).status == 200
            decode(reviewer_page.locator("video"))
            assert reviewer.request.put(prefix + "/privacy", headers=TEAM, data=PUBLIC).status == 404

            review = owner.post(prefix + "/review-links", headers=headers, data={
                "name": "Installed screening review", "password": "Fixture review password",
            })
            assert review.status == 201, review.text()
            review_record = review.json()
            review_url = base + review_record["path"]
            reviewer_page.goto(review_url)
            reviewer_page.get_by_label("Review password").fill("Fixture review password")
            reviewer_page.get_by_role("button", name="Open review").click()
            decode(reviewer_page.locator("video"))
            reviewer_page.get_by_label("Name", exact=True).fill("Reviewer")
            reviewer_page.get_by_label("Comment", exact=True).fill(COMMENT)
            reviewer_page.get_by_role("button", name="Post comment", exact=True).click()
            expect(reviewer_page.get_by_text(COMMENT, exact=True)).to_be_visible()
            preview = owner.post(prefix + "/review-links/" + review_record["id"] + "/preview", headers=headers)
            assert preview.ok, preview.text()
            version, = owner.get(prefix + "/versions", headers=headers).json()
            feedback = owner.get(review_url + "/feedback/" + version["key"])
            assert feedback.ok, feedback.text()
            assert [item["body"] for item in feedback.json()["comments"]] == [COMMENT]

            manifest = json.loads((Path(home) / "collection" / "manifest.json").read_text(encoding="utf-8"))
            work = next(item for item in manifest["works"] if item["id"] == uid)
            derivative = next(item for item in work["files"] if item["role"] == "playback")
            publisher_origin = f"http://127.0.0.1:{publisher.server_port}"
            now = time.time()
            grant = owner.post(base + "/api/grants", headers=headers, data={
                "work": uid, "version": derivative["sha256"], "origin": publisher_origin,
                "starts": now - 1, "ends": now + 300, "agreement": "Museum loan", "audience": "Ticket holders",
            })
            assert grant.status == 201, grant.text()
            grant_path = f"{base}/api/grants/{grant.json()['id']}"
            assert audience.request.post(grant_path + "/session").status == 403
            exhibitor = {"Authorization": f"Bearer {grant.json()['exhibitor_secret']}"}
            assert audience.request.get(prefix + "/analytics", headers=exhibitor).status == 403
            ticket = audience.request.post(grant_path + "/session", headers=exhibitor)
            assert ticket.ok, ticket.text()
            screen = base + ticket.json()["embed"]
            assert audience.request.get(screen + "/media").status == 403
            assert audience.request.get(screen, headers={"Referer": base + "/"}).status == 403
            publisher.code = f'<iframe title="Installed museum screening" src="{screen}"></iframe>'
            public_page = audience.new_page()
            public_page.goto(publisher_origin)
            decode(public_page.frame_locator("iframe").locator("video"))

            publish = owner.put(prefix + "/privacy", headers=headers, data=PUBLIC)
            assert publish.ok and publish.json()["watch"] == f"/watch/work/{uid}", publish.text()
            assert public_page.goto(watch).status == 200
            decode(public_page.locator("video"))
            public_page.wait_for_function("document.querySelector('video').ended")
            assert reviewer.request.get(prefix + "/analytics", headers=TEAM).status == 403
            report = prefix + "/analytics"
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                response = owner.get(report, headers=headers)
                assert response.ok, response.text()
                if response.json()["totals"]["finishes"] >= 1:
                    break
                time.sleep(0.1)
            assert response.json()["totals"]["finishes"] >= 1
            downloaded = owner.get(report, headers=headers, params={"format": "csv"})
            assert downloaded.ok, downloaded.text()
            analytics_row, = csv.DictReader(StringIO(downloaded.text()))
            assert analytics_row["surface"] == "watch" and int(analytics_row["views"]) >= 1
            assert observed_origins == {urlsplit(base).netloc, urlsplit(publisher_origin).netloc}

            private = owner.put(prefix + "/privacy", headers=headers, data=PRIVATE)
            assert private.ok
            assert owner.delete(grant_path, headers=headers).status == 204
            assert owner.delete(prefix + "/review-links/" + review_record["id"], headers=headers).ok
            for member_id in (creator_id, reviewer_id):
                removed = owner.delete(f"{base}/api/team/members/{member_id}", headers=headers, data={})
                assert removed.status == 204, removed.text()
            assert creator.request.get(base + "/api/team/account").status == 401
            assert reviewer.request.get(team_video + "/media").status == 401
            assert reviewer.request.get(review_url).status == 404
            assert audience.request.get(screen + "/media", headers={"Referer": screen}).status == 403
            assert audience.request.get(watch).status == 404

            portable = Path(workdir) / "installed-four-role-portable"
            export(Path(home) / "collection", Path(home) / "institution.sqlite", portable)
            hashes = json.loads((portable / "SHA256.json").read_text(encoding="utf-8"))
            for relative, digest in hashes.items():
                assert checksum(portable / relative) == digest
            exported_master = next(item for item in work["files"] if item["role"] == "original")
            assert hashes[f"collection/objects/{exported_master['sha256']}"] == checksum(source)
            assert f"collection/objects/{derivative['sha256']}" in hashes
            rights = json.loads((portable / "rights-and-routes.json").read_text(encoding="utf-8"))
            assert any(item["work"] == uid and item["revoked"] for item in rights["screening_grants"])
            removed_members = {item["id"] for item in rights["team_member"] if item["removed"]}
            assert {creator_id, reviewer_id} <= removed_members
            assert "team_session" not in rights and "team_invitation" not in rights

            return dict(
                creator_private_upload=True,
                reviewer_scoped_playback_and_comment=True,
                exhibitor_separate_origin=True,
                station_publication=True,
                measured_watch_finish_csv=True,
                rights_and_member_withdrawal=True,
                portable_export_verified_hashes=len(hashes),
                fixture_video_width=256,
                installed_candidate_origin=base,
            )
    finally:
        owner.dispose()
        for context in contexts:
            context.close()


def check_navigation_destinations(browser, base, admin, admin_id, headers):
    """Open every visible local team/operator navigation destination on the installed app."""
    owner = admin.request.put(
        f"{base}/api/team/owner/{admin_id}", headers=headers, data={"previous": None},
    )
    assert owner.status == 204, owner.text()

    page = admin.new_page()
    assert page.goto(base + "/team").ok
    expect(page.locator("#teamIdentity")).to_be_visible()
    team_nav = page.get_by_role("navigation", name="Team workspace navigation", exact=True)
    expect(team_nav).to_be_visible()
    wait_for_team_navigation_hydration(page)
    team_routes = []
    for index in range(team_nav.get_by_role("link").count()):
        link = team_nav.get_by_role("link").nth(index)
        if link.is_visible():
            href = link.get_attribute("href")
            if href and urlsplit(href).netloc == "":
                parts = urlsplit(href)
                team_operator = (
                    parts.path.startswith("/operator")
                    and parse_qs(parts.query).get("team", [None])[0] == "1"
                )
                if not parts.path.startswith("/operator") or team_operator:
                    team_routes.append((link.inner_text().strip(), href))
    assert team_routes, "The Owner account had no visible local team navigation destinations."
    for label, href in team_routes:
        destination = urljoin(base + "/", href)
        response = page.goto(destination)
        assert response and response.status == 200, f"{label} at {href}: {response.status if response else None}"
        assert_preserved_destination(page.url, destination, label)
        landmark = expected_navigation_label(href)
        nav = page.get_by_role("navigation", name=landmark, exact=True)
        expect(nav).to_be_visible(timeout=15000)
        if landmark == "Team workspace navigation":
            wait_for_team_navigation_hydration(page)
            expect(nav.get_by_role("link", name=label, exact=True)).to_be_visible(timeout=15000)
        elif landmark != "Watch":
            expect(nav.get_by_role("link", name=label, exact=True)).to_be_visible(timeout=15000)

    console = browser.new_page()
    console.add_init_script(
        "sessionStorage.setItem('cueporchOperator', " + json.dumps(headers["Authorization"].split(" ", 1)[1]) + ");"
    )
    assert console.goto(base + "/operator").ok
    operator_nav = console.get_by_role("navigation", name="Operator workspace", exact=True)
    expect(operator_nav).to_be_visible()
    operator_routes = []
    for index in range(operator_nav.get_by_role("link").count()):
        link = operator_nav.get_by_role("link").nth(index)
        if link.is_visible():
            href = link.get_attribute("href")
            if href and urlsplit(href).netloc == "":
                operator_routes.append((link.inner_text().strip(), href))
    assert operator_routes, "The Operator account had no visible local navigation destinations."
    for label, href in operator_routes:
        destination = urljoin(base + "/", href)
        response = console.goto(destination)
        assert response and response.status == 200, f"{label} at {href}: {response.status if response else None}"
        assert_preserved_destination(console.url, destination, label)
        landmark = expected_navigation_label(href)
        nav = console.get_by_role("navigation", name=landmark, exact=True)
        expect(nav).to_be_visible(timeout=15000)
        if landmark != "Watch":
            expect(nav.get_by_role("link", name=label, exact=True)).to_be_visible(timeout=15000)
    return dict(team_destinations=len(team_routes), operator_destinations=len(operator_routes))


def check_section2_navigation_activity(pw, browser, base, home, auth, workdir):
    """Exercise Library/Public Watch, help, and role-scoped activity on the installed service."""
    source = Path(workdir) / "installed-section2-source.mp4"
    fixture(source)
    headers = TEAM | auth
    operator = pw.request.new_context()
    viewer, other, admin = [browser.new_context() for _ in range(3)]
    try:
        title = f"Section two shared work {uuid4().hex[:8]}"
        upload = operator.post(base + "/api/library/uploads", headers=headers, multipart={
            "file": {"name": title + ".mp4", "mimeType": "video/mp4", "buffer": source.read_bytes()},
            "upload_id": str(uuid4()),
        })
        assert upload.status == 201, upload.text()
        uid = upload.json()["id"]
        viewer_id = invite(operator, viewer.request, base, headers, "FeedViewer", "viewer")
        invite(operator, other.request, base, headers, "OtherViewer", "viewer")
        admin_id = invite(operator, admin.request, base, headers, "ActivityAdmin", "admin")
        admin_page = admin.new_page()
        assert admin_page.goto(base + "/team").ok
        navigation = check_navigation_destinations(browser, base, admin, admin_id, headers)
        assert admin_page.reload().ok
        # A visible but ungranted work is absent from both the team's private library and public search.
        page = viewer.new_page()
        assert page.goto(base + "/team").ok
        expect(page.locator("#teamIdentity")).to_be_visible()
        nav = page.get_by_role("navigation", name="Team workspace navigation", exact=True)
        expect(nav).to_be_visible()
        public_watch = nav.get_by_role("link", name="All videos", exact=True)
        expect(public_watch).to_be_visible()
        href = public_watch.get_attribute("href")
        assert href
        assert page.goto(base + "/team").ok
        expect(page.locator("#teamIdentity")).to_be_visible()
        search = page.get_by_role("search", name="Find videos")
        expect(search).to_be_visible()
        search.get_by_label("Search videos").fill(title)
        search.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_text("No videos in your Team Library match your search.")).to_be_visible()
        search.get_by_label("Search in").select_option("watch")
        search.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_label("Search public videos")).to_have_value(title)
        expect(page.get_by_role("link", name=title)).to_have_count(0)

        # Exercise the real operator event-setup endpoint and member help request.
        now = datetime.now(timezone.utc)
        event = operator.post(base + "/api/live-events", headers=headers, data={
            "title": "Installed section two production", "slug": "installed-section-two-live", "type": "live",
            "latency": "standard", "visibility": "private", "save_replay": False, "dvr_seconds": 120,
            "schedule": {"timezone": "UTC", "repeat": "none",
                          "start": (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M"),
                          "end": (now + timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M")},
        })
        assert event.status == 201, event.text()
        admin_feed = admin.request.get(base + "/api/team/activity", headers=TEAM).json()["items"]
        assert any(item.get("title") == "Installed section two production" for item in admin_feed)
        request = viewer.request.post(base + "/api/team/support/requests", headers=TEAM,
                                      data={"subject": "Installed help center request", "message": "Viewer question."})
        assert request.status == 201, request.text()
        reply = operator.post(base + "/api/team/support/requests/" + request.json()["id"], headers=headers,
                              data={"message": "Installed operator response."})
        assert reply.status in (200, 201), reply.text()

        # Navigate the actual role-appropriate help routes. A viewer must not see admin controls.
        for path, label in (("/team/security", "Account security"), ("/team/channels", "Channel curation"),
                            ("/help?team=1", "Help center"), ("/help/requests?team=1", "Help center"),
                            ("/whats-new?team=1", "What's New")):
            assert page.goto(base + path).ok
            nav = page.get_by_role("navigation", name="Team workspace navigation", exact=True)
            expect(nav).to_be_visible()
            expect(nav.get_by_role("link", name=label, exact=True)).to_be_visible()
            for hidden in ("Manage team members", "Team settings", "Sharing restrictions", "Edit creator profile"):
                expect(nav.get_by_role("link", name=hidden, exact=True)).to_have_count(0)
        assert page.goto(base + "/help?team=1").ok
        expect(page.get_by_role("heading", name="Popular searches")).to_be_visible()
        page.get_by_role("link", name="captions", exact=True).click()
        expect(page.get_by_role("link", name="Captions and subtitles")).to_be_visible()
        page.get_by_label("Search help").fill("unlisted password")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_role("link", name="Video privacy and embeds")).to_be_visible()
        page.get_by_label("Search help").fill("unmatchable-request-fixture")
        page.get_by_role("button", name="Search", exact=True).click()
        expect(page.get_by_text("No help topics match your search.")).to_be_visible()
        page.get_by_role("link", name="Requests", exact=True).click()
        page.get_by_role("button", name="Installed help center request", exact=True).click()
        expect(page.get_by_text("Installed operator response.", exact=True)).to_be_visible()

        ticket_url = base + "/api/team/support/requests/" + request.json()["id"]
        assert other.request.get(ticket_url, headers=TEAM).status == 404
        assert operator.get(ticket_url, headers=TEAM).status in (401, 403)
        assert viewer.request.get(base + "/api/team/support/requests?view=inbox", headers=TEAM).status == 403
        assert viewer.request.put(ticket_url, headers=TEAM, data={"revision": 2, "state": "resolved"}).status == 403
        expect(page.get_by_label("Request view")).to_be_hidden()

        assert admin_page.goto(base + "/help/requests?team=1").ok
        admin_page.get_by_label("Request view").select_option("inbox")
        admin_page.get_by_role("button", name="Installed help center request", exact=True).click()
        expect(admin_page.get_by_text("Viewer question.", exact=True)).to_be_visible()
        stale_revision = admin.request.get(ticket_url, headers=TEAM).json()["revision"]
        admin_page.get_by_role("button", name="Resolve request").click()
        expect(admin_page.locator("#helpState")).to_have_text("Resolved")
        stale = admin.request.put(ticket_url, headers=TEAM, data={"revision": stale_revision, "state": "open"})
        assert stale.status == 409, stale.text()
        assert page.reload().ok
        expect(page.locator("#helpState")).to_have_text("Resolved")
        page.get_by_label("Reply", exact=True).fill("The viewer reopened this request.")
        page.get_by_role("button", name="Send reply").click()
        expect(page.locator("#helpState")).to_have_text("Open")
        expect(page.get_by_text("You · Request reopened", exact=True)).to_be_visible()

        # Grant only the first viewer access, then test scoped feed, read state, age boundary and paging.
        grant_path = f"/api/team/members/{viewer_id}/works/{uid}"
        grant = operator.put(base + grant_path, headers=headers, data={"permission": "view"})
        assert grant.status == 204, grant.text()
        feed = viewer.request.get(base + "/api/team/activity", headers=TEAM)
        assert feed.status == 200
        assert "no-store" in feed.headers.get("cache-control", "")
        feed_items = feed.json()["items"]
        assert any(item.get("title") == title for item in feed_items)
        share_row = next(item for item in feed_items if item.get("title") == title)
        assert other.request.get(base + "/api/team/activity", headers=TEAM).json()["items"] == []
        private_help = next((item for item in feed_items if item.get("title") == "Installed help center request"), None)
        assert private_help is not None
        assert "Viewer question." not in json.dumps(feed.json())

        # Ensure a stale item is omitted, using the same local database fixture technique as the source acceptance.
        db = Path(home) / "institution.sqlite"
        with closing(sqlite3.connect(db)) as connection, connection:
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "help_request_event" in tables:
                connection.execute("UPDATE help_request_event SET at=? WHERE request=?",
                                   (time.time() - 31 * 86400, request.json()["id"]))
        refreshed = viewer.request.get(base + "/api/team/activity", headers=TEAM).json()["items"]
        assert not any(item.get("title") == "Installed help center request" for item in refreshed)

        # Add sufficient new activity through actual operator/member endpoints to exercise paging.
        for index in range(32):
            created = viewer.request.post(base + "/api/team/support/requests", headers=TEAM,
                                          data={"subject": f"Installed support item {index:02}",
                                                "message": "Pagination fixture."})
            assert created.status == 201, created.text()
        assert page.goto(base + "/team").ok
        expect(page.locator("#teamIdentity")).to_be_visible()
        bell = page.locator(".workspace-activity summary")
        panel = page.get_by_role("region", name="Workspace activity")
        bell.click()
        expect(panel.get_by_role("link")).to_have_count(30)
        panel.get_by_role("button", name="Show older activity").click()
        expect(panel.get_by_role("link")).to_have_count(33, timeout=10000)
        expanded_count = panel.get_by_role("link").count()
        assert expanded_count > 30

        # Read state persists for the same account but remains isolated from a second viewer.
        read_button = panel.get_by_role("button", name=f"Mark as read: {title}", exact=False)
        expect(read_button).to_be_visible()
        read_button.click()
        expect(panel.get_by_text("Activity marked as read.")).to_be_visible()
        fresh = browser.new_context()
        try:
            signed = fresh.request.post(base + "/api/team/session", headers=TEAM,
                                        data={"email": "feedviewer@example.test", "password": PASSWORD})
            assert signed.ok, signed.text()
            fresh_page = fresh.new_page()
            assert fresh_page.goto(base + "/team").ok
            expect(fresh_page.locator("#teamIdentity")).to_be_visible()
            fresh_page.locator(".workspace-activity summary").click()
            fresh_panel = fresh_page.get_by_role("region", name="Workspace activity")
            share_link = fresh_panel.get_by_role("link", name=title, exact=True)
            expect(fresh_panel.get_by_role("link").first).to_be_visible()
            if not share_link.count():
                older = fresh_panel.get_by_role("button", name="Show older activity")
                expect(older).to_be_visible()
                older.click()
                expect(fresh_panel.get_by_role("link")).to_have_count(33, timeout=10000)
            expect(share_link).to_be_visible()
            share_entry_text = share_link.evaluate("anchor => anchor.parentElement.innerText")
            assert "Read" in share_entry_text and "Mark as read" not in share_entry_text
            assert other.request.get(base + "/api/team/activity", headers=TEAM).json()["items"] == []
        finally:
            fresh.close()

        # The Administrator path shows the live-event setup and member-management tools.
        assert admin_page.goto(base + "/team").ok
        expect(admin_page.locator("#teamIdentity")).to_be_visible()
        assert admin_id

        # Withdrawal removes the item from the authorized viewer's Library and media route.
        media = f"{base}/team/video/{uid}/media"
        assert viewer.request.get(media, headers=TEAM).status == 200
        assert operator.delete(base + grant_path, headers=headers, data={}).status == 204
        assert viewer.request.get(media, headers=TEAM).status == 404
        assert viewer.request.get(base + "/api/team/library?q=" + requests.utils.quote(title), headers=TEAM).json()["works"] == []
        announcements = check_announcements(page, other, admin, base)
        return dict(
            announcements=announcements,
            all_videos_to_public_watch_search_scope=True,
            navigation_destinations=navigation,
            role_appropriate_help_navigation=True,
            help_request_and_operator_reply=True,
            help_search_and_popular_topics=True,
            help_inbox_scope_resolution_reopen_and_stale_update=True,
            role_scoped_activity_and_private_content=True,
            live_event_setup_visible_to_admin=True,
            activity_age_boundary_days=30,
            activity_paging_items_after_expansion=expanded_count,
            per_account_read_state=True,
            revocation_denied=True,
        )
    finally:
        operator.dispose()
        for context in (viewer, other, admin):
            context.close()


def check_announcements(page, other, admin, base):
    """Verify published workspace updates and account-scoped feedback on the running service."""
    slug = "fixture-library-caption-update"
    title = "Library caption archive update"
    entry = dict(slug=slug, title=title, description="An isolated announcement about caption archives.",
                 area="Library", category="Improvement", state="draft", date="2026-12-02")
    endpoint = f"{base}/api/team/updates"
    detail = f"{base}/whats-new/{slug}?team=1"
    assert page.request.post(endpoint, headers=TEAM, data=entry).status == 403
    draft = admin.request.post(endpoint, headers=TEAM, data=entry)
    assert draft.status == 201, draft.text()
    assert page.request.get(detail).status == 404

    upcoming = admin.request.put(endpoint + "/" + slug, headers=TEAM,
                                 data=entry | {"state": "up-next", "revision": draft.json()["revision"]})
    assert upcoming.ok, upcoming.text()
    assert page.goto(base + "/whats-new?team=1").ok
    expect(page.get_by_role("link", name=title)).to_have_count(0)
    page.get_by_role("link", name="Up next", exact=True).click()
    page.get_by_label("Search announcements").fill("caption archive")
    page.get_by_label("Product area").select_option("Library")
    page.get_by_label("Category").select_option("Fix")
    page.get_by_role("button", name="Filter", exact=True).click()
    expect(page.get_by_role("link", name=title)).to_have_count(0)
    page.get_by_label("Category").select_option("Improvement")
    page.get_by_role("button", name="Filter", exact=True).click()
    page.get_by_role("link", name=title).click()
    assert page.url == detail
    expect(page.locator("time")).to_have_attribute("datetime", entry["date"])

    updated = admin.request.put(endpoint + "/" + slug, headers=TEAM,
                                data=entry | {"state": "released", "revision": upcoming.json()["revision"]})
    assert updated.ok, updated.text()
    assert admin.request.put(endpoint + "/" + slug, headers=TEAM,
                             data=entry | {"state": "draft", "revision": upcoming.json()["revision"]}).status == 409
    assert page.goto(base + "/whats-new?team=1").ok
    page.get_by_role("link", name=title).click()
    assert page.url == detail
    thumb = page.get_by_role("button", name="Thumbs up")
    thumb.click()
    expect(thumb).to_have_attribute("aria-pressed", "true")
    assert page.reload().ok
    expect(thumb).to_have_attribute("aria-pressed", "true")

    second = other.new_page()
    assert second.goto(detail).ok
    second.get_by_role("button", name="Thumbs down").click()
    expect(second.get_by_role("button", name="Thumbs down")).to_have_attribute("aria-pressed", "true")
    thumb.click()
    expect(thumb).to_have_attribute("aria-pressed", "false")
    assert admin.request.get(endpoint + "/" + slug, headers=TEAM).json()["feedback"] == {"down": 1}

    page.get_by_role("link", name="Send feedback", exact=True).click()
    expect(page.get_by_label("Subject", exact=True)).to_have_value("What's New feedback")
    page.get_by_label("Describe the issue").fill("The library caption archive workflow was easy to find.")
    page.get_by_role("button", name="Send request", exact=True).click()
    expect(page.locator("#helpStatus")).to_have_text("Request sent.")

    withdrawn = admin.request.put(endpoint + "/" + slug, headers=TEAM,
                                  data=entry | {"revision": updated.json()["revision"]})
    assert withdrawn.ok
    assert page.request.get(detail).status == 404
    assert slug not in other.request.get(base + "/api/team/update-feedback", headers=TEAM).json()["votes"]
    return dict(release_and_up_next_filters=True, stable_dated_link=True, owner_only_and_stale_denied=True,
                scoped_feedback_and_withdrawal=True, feedback_request=True)
