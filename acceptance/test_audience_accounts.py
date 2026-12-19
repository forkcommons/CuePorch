"""Verify viewer, operator, and team account navigation paths and links."""

from contextlib import ExitStack
from html import unescape
import re

from institution import create_app


def _nav(markup, pattern):
    match = re.search(pattern, markup, re.S)
    assert match, pattern
    return match.group(0)


def _link(block, href, label):
    block = unescape(block)
    pattern = (
        r'<a\b[^>]*href="' + re.escape(href) + r'"[^>]*>'
        + re.escape(label) + r'</a>'
    )
    match = re.search(pattern, block)
    assert match, f"Missing navigation link {href} ({label})"
    return match.group(0)


def _current(block, href, label):
    link = _link(block, href, label)
    assert 'aria-current="page"' in link, link
    assert block.count('aria-current="page"') == 1, block
    return link


def test_viewer_account_and_workspace_navigation_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    monkeypatch.setattr("institution.review_push.start", lambda *args, **kwargs: None)
    (tmp_path / "objects").mkdir()
    (tmp_path / "manifest.json").write_text(
        '{"institution":"station","schema":1,"works":[]}', encoding="utf-8"
    )
    operator = "a" * 40
    app = create_app(tmp_path, tmp_path / "station.sqlite", operator, "station")
    client = app.test_client()
    staff = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)

        policy_urls = {
            "privacy": "https://station.example/privacy",
            "terms": "https://station.example/terms",
            "cookies": "https://station.example/cookies",
        }
        saved = client.put(
            "/api/team/settings",
            headers=staff,
            data={"name": "Station", "accent": "#112233", "revision": "", **policy_urls},
            content_type="multipart/form-data",
        )
        assert saved.status_code == 200, saved.get_data(as_text=True)
        assert saved.json["policy_links"] == policy_urls

        viewer_destinations = [
            ("/watch", "Explore"),
            ("/watch/picks", "Staff Picks"),
            ("/watch/categories", "Categories"),
            ("/watch/channels", "Channels"),
            ("/watch/feed", "Feed"),
            ("/watch/later", "Watch Later"),
            ("/watch/liked", "Liked videos"),
            ("/watch/collections", "Collections"),
            ("/watch/groups", "Groups"),
            ("/account", "Viewer account"),
        ]
        viewer_pages = [
            "/",
            "/watch",
            "/watch/picks",
            "/watch/categories",
            "/watch/channels",
            "/watch/feed",
            "/watch/later",
            "/watch/liked",
            "/watch/collections",
            "/watch/groups",
            "/account",
            "/account/security",
            "/account/reset",
        ]
        for path in viewer_pages:
            response = client.get(path)
            assert response.status_code == 200, (path, response.get_data(as_text=True)[:200])
            markup = response.get_data(as_text=True)
            nav = _nav(markup, r'<nav class="viewer-watch-nav".*?</nav>')
            for href, label in viewer_destinations:
                _link(nav, href, label)
            assert 'data-interface-theme-toggle' in nav
            assert markup.count("data-interface-theme-toggle") == 1, path
            assert "data-team-navigation" not in markup, path
            assert "Dark mode" in nav
            for url in policy_urls.values():
                expected = f'href="{url}" rel="noreferrer"'
                assert expected in markup, (path, expected)
                assert markup.count(f'href="{url}"') == 1, (path, url)
                if path == "/account":
                    assert expected not in nav
                else:
                    assert expected in nav

        for path, href, label in (
            ("/", "/watch", "Explore"),
            ("/watch", "/watch", "Explore"),
            ("/watch/picks", "/watch/picks", "Staff Picks"),
            ("/watch/categories", "/watch/categories", "Categories"),
            ("/watch/channels", "/watch/channels", "Channels"),
            ("/watch/feed", "/watch/feed", "Feed"),
            ("/watch/later", "/watch/later", "Watch Later"),
            ("/watch/liked", "/watch/liked", "Liked videos"),
            ("/watch/collections", "/watch/collections", "Collections"),
            ("/watch/groups", "/watch/groups", "Groups"),
            ("/account", "/account", "Viewer account"),
            ("/account/security", "/account", "Viewer account"),
            ("/account/reset", "/account", "Viewer account"),
        ):
            markup = client.get(path).get_data(as_text=True)
            nav = _nav(markup, r'<nav class="viewer-watch-nav".*?</nav>')
            _current(nav, href, label)

        account_page = client.get("/account").get_data(as_text=True)
        assert 'href="/account/security">Account security</a>' in account_page
        policies = _nav(account_page, r'<nav aria-label="Workspace policies">.*?</nav>')
        for url in policy_urls.values():
            assert f'href="{url}" rel="noreferrer"' in policies
            assert account_page.count(f'href="{url}"') == 1

        security = client.get("/account/security").get_data(as_text=True)
        assert 'href="/account">Back to viewer account</a>' in security
        assert "viewer-watch-nav" in security
        assert "data-team-navigation" not in security
        recovery = client.get("/account/reset").get_data(as_text=True)
        assert 'href="/account">Return to sign in</a>' in recovery
        assert "viewer-watch-nav" in recovery
        assert "data-team-navigation" not in recovery

        operator_page = client.get("/operator")
        assert operator_page.status_code == 200
        operator_markup = operator_page.get_data(as_text=True)
        operator_nav = _nav(operator_markup, r'<nav aria-label="Operator workspace">.*?</nav>')
        for href, label in (
            ("/operator", "Home"),
            ("/watch", "Watch"),
            ("/operator/staff-picks", "Staff Picks"),
            ("/watch/later", "Watch Later"),
            ("/watch/liked", "Liked videos"),
            ("/watch/collections", "Collections"),
            ("/watch/categories", "Categories"),
            ("/watch/channels", "Channels"),
            ("/watch/groups", "Groups"),
            ("/account", "Viewer account"),
            ("/operator/library", "Library"),
            ("/operator/live-events", "Live events"),
            ("/operator/event-series", "Event Series"),
            ("/operator/showcases", "Showcases"),
            ("/operator/exhibitions", "Exhibitions"),
            ("/operator/analytics", "Analytics"),
            ("/operator/record", "Record Studio"),
            ("/operator/brand-kits", "Brand kits"),
            ("/operator/presets", "Preset transfer"),
            ("/operator/integrations", "Integrations"),
            ("/operator/migration", "Move from Vimeo"),
            ("/operator/library?view=deleted", "Recently deleted"),
            ("/whats-new", "What's New"),
            ("/help", "Help"),
        ):
            _link(operator_nav, href, label)
        for url in policy_urls.values():
            assert f'href="{url}" rel="noreferrer"' in operator_nav
            assert operator_markup.count(f'href="{url}"') == 1
        assert operator_markup.count("data-interface-theme-toggle") == 1
        assert "Dark mode" in operator_markup
        assert client.get("/operator/staff-picks").status_code == 200
        assert client.get("/operator/library").status_code == 200

        team_page = client.get("/team")
        assert team_page.status_code == 200
        team_markup = team_page.get_data(as_text=True)
        team_nav = _nav(
            team_markup,
            r'<nav aria-label="Team workspace navigation" data-team-navigation>.*?</nav>',
        )
        for href, label in (
            ("/team", "Team workspace"),
            ("/watch", "All videos"),
            ("/watch/picks", "Staff Picks"),
            ("/watch/later", "Watch Later"),
            ("/watch/liked", "Liked videos"),
            ("/watch/collections", "Collections"),
            ("/watch/categories", "Categories"),
            ("/watch/channels", "Channels"),
            ("/watch/groups", "Groups"),
            ("/account", "Viewer account"),
            ("/team/security", "Account security"),
            ("/team/integrations", "My connected apps"),
            ("/team/channels", "Channel curation"),
            ("/team/profile", "Edit creator profile"),
            ("/operator", "Operator console"),
            ("/operator/library", "Manage Library"),
            ("/team/members", "Manage team members"),
            ("/team/settings", "Team settings"),
            ("/team/session-policy", "Session controls"),
            ("/team/sharing-policy", "Sharing restrictions"),
            ("/team/ai", "AI settings"),
            ("/team/analytics", "Team analytics"),
            ("/team/identity", "Single sign-on"),
            ("/team/workspaces", "Manage workspace links"),
        ):
            _link(team_nav, href, label)
        for url in policy_urls.values():
            assert f'href="{url}" rel="noreferrer"' in team_nav
            assert team_markup.count(f'href="{url}"') == 1
        assert team_markup.count("data-interface-theme-toggle") == 1
        assert "Dark mode" in team_markup

        team_security = client.get("/team/security")
        assert team_security.status_code == 200
        team_security_markup = team_security.get_data(as_text=True)
        assert "data-team-navigation" in team_security_markup
        assert team_security_markup.count("data-interface-theme-toggle") == 1
        for url in policy_urls.values():
            assert team_security_markup.count(f'href="{url}"') == 1
        team_recovery = client.get("/team/reset")
        assert team_recovery.status_code == 200
        team_recovery_markup = team_recovery.get_data(as_text=True)
        assert 'href="/team">Return to sign in</a>' in team_recovery_markup
        assert "data-team-navigation" in team_recovery_markup
        assert "viewer-watch-nav" not in team_recovery_markup
        assert team_recovery_markup.count("data-interface-theme-toggle") == 1
        for url in policy_urls.values():
            assert f'href="{url}" rel="noreferrer"' in team_recovery_markup
            assert team_recovery_markup.count(f'href="{url}"') == 1

        for path in ("/watch/later", "/watch/liked", "/watch/collections", "/watch/feed", "/watch/groups"):
            response = client.get(path, base_url="http://192.0.2.10")
            assert response.status_code == 200, path
            assert "viewer-watch-nav" in response.get_data(as_text=True)
        assert client.get("/account", base_url="http://192.0.2.10").status_code == 403
