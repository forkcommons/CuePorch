"""Verify navigation landmark expectations against installed templates and routes."""

from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

import pytest

from installed_parity_journey import assert_preserved_destination, expected_navigation_label


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"

TEMPLATE_ENDPOINTS = {
    "watch_later_page": "/watch/later",
    "liked_videos_page": "/watch/liked",
    "viewer_collections_page": "/watch/collections",
    "community_groups_page": "/watch/groups",
    "viewer_account_page": "/account",
    "help_center": "/help",
    "whats_new": "/whats-new",
    "team_security_page": "/team/security",
    "operator_picks": "/operator/staff-picks",
    "brand_kits_page": "/operator/brand-kits",
}


def template(name):
    return (TEMPLATES / name).read_text(encoding="utf8")


def template_aria_label(name):
    match = re.search(r'<nav[^>]*\baria-label="([^"]+)"', template(name))
    assert match, f"{name} has no navigation aria-label"
    return match.group(1)


def resolve_template_href(expression):
    if expression[0] in "'\"":
        return expression[1:-1]
    match = re.fullmatch(r"url_for\((?P<args>.*)\)", expression)
    assert match, expression
    parts = [part.strip() for part in match.group("args").split(",")]
    endpoint = parts[0].strip("'\"")
    options = {}
    for part in parts[1:]:
        name, value = part.split("=", 1)
        options[name.strip()] = value.strip().strip("'\"")
    if endpoint == "catalog":
        section = options.get("section", "")
        return f"/watch/{section}" if section else "/watch"
    route = TEMPLATE_ENDPOINTS[endpoint]
    query = "&".join(f"{name}={value}" for name, value in options.items() if value)
    return route + (f"?{query}" if query else "")


def template_destinations(name):
    block = re.search(r"{% set destinations = \[(.*?)\n\] %}", template(name), re.S)
    assert block, f"{name} has no navigation destinations list"
    pattern = re.compile(
        r"""^\(\s*(['"])(?P<title>.*?)\1\s*,\s*"""
        r"""(?P<href>'[^']*'|"[^"]*"|url_for\([^)]*\))\s*,"""
    )
    hrefs = []
    for line in block.group(1).splitlines():
        entry = pattern.match(line.strip())
        if entry:
            hrefs.append(resolve_template_href(entry.group("href")))
    assert hrefs, f"{name} has no destination hrefs"
    return hrefs


def expected_template_landing(href):
    parts = urlsplit(href)
    team = parse_qs(parts.query).get("team", [None])[0] == "1"
    if parts.path in ("/operator/presets", "/operator/brand-kits", "/team/presets"):
        return "Team workspace navigation" if team else "Operator workspace"
    if parts.path == "/team" or parts.path.startswith("/team/") or team:
        return "Team workspace navigation"
    if parts.path == "/operator" or parts.path.startswith("/operator/"):
        return "Operator workspace"
    if parts.path in ("/help", "/whats-new") or parts.path.startswith(("/help/", "/whats-new/")):
        return "Operator workspace"
    return "Watch"


def test_navigation_templates_declare_expected_aria_labels():
    watch = template("viewer_watch_nav.html")
    default = re.search(
        r"""aria-label="\{\{ viewer_labels\.watch if viewer_labels is defined else '([^']+)' \}\}\"""",
        watch,
    )
    assert default and default.group(1) == "Watch"
    team_label = template_aria_label("team_navigation.html")
    operator_label = template_aria_label("operator_navigation.html")
    assert team_label == "Team workspace navigation"
    assert operator_label == "Operator workspace"
    assert expected_navigation_label("/watch") == default.group(1)
    assert expected_navigation_label("/team") == team_label
    assert expected_navigation_label("/operator") == operator_label


def test_team_navigation_template_destinations_match_landmarks():
    hrefs = template_destinations("team_navigation.html")
    required = {
        "/team", "/team/settings", "/team/workspaces", "/team/ai", "/team/analytics",
        "/team/channels", "/team/profile", "/team/members", "/team/organization-link",
        "/team/account-link", "/team/organization", "/team/session-policy",
        "/team/sharing-policy", "/team/identity", "/team/security",
        "/team/presets?team=1",
        "/operator/presets?team=1", "/operator/brand-kits?team=1",
        "/help?team=1", "/whats-new?team=1",
    }
    assert required <= set(hrefs)
    for href in hrefs:
        assert expected_navigation_label(href) == expected_template_landing(href), href


def test_operator_navigation_template_destinations_match_landmarks():
    hrefs = template_destinations("operator_navigation.html")
    required = {
        "/operator", "/operator/live-events", "/operator/record", "/operator/analytics",
        "/operator/exhibitions", "/operator/integrations", "/operator/migration",
        "/operator/staff-picks", "/operator/library?view=deleted", "/team/presets", "/help", "/whats-new",
    }
    assert required <= set(hrefs)
    for href in hrefs:
        assert expected_navigation_label(href) == expected_template_landing(href), href


@pytest.mark.parametrize(
    ("template_name", "route_source"),
    [
        ("brand_kits.html", "team_brand_kits.py"),
        ("help_center.html", "workspace_help.py"),
        ("workspace_preset_transfer.html", "workspace_preset_import.py"),
        ("workspace_presets.html", "unified_presets.py"),
        ("workspace_updates.html", "workspace_updates.py"),
    ],
)
def test_team_mode_pages_switch_to_team_navigation_on_first_team_value(template_name, route_source):
    markup = template(template_name)
    assert '{% if team %}{% include "team_navigation.html" %}' in markup
    assert '{% else %}{% include "operator_navigation.html" %}{% endif %}' in markup
    assert 'request.args.get("team") == "1"' in (ROOT / route_source).read_text(encoding="utf8")


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/team", "Team workspace navigation"),
        ("/team/", "Team workspace navigation"),
        ("/team/security", "Team workspace navigation"),
        ("/team/integrations", "Team workspace navigation"),
        ("/team/channels", "Team workspace navigation"),
        ("/team/profile", "Team workspace navigation"),
        ("/team/members", "Team workspace navigation"),
        ("/team/settings", "Team workspace navigation"),
        ("/team/workspaces", "Team workspace navigation"),
        ("/team/ai", "Team workspace navigation"),
        ("/team/analytics", "Team workspace navigation"),
        ("/team/identity", "Team workspace navigation"),
        ("/team/session-policy", "Team workspace navigation"),
        ("/team/sharing-policy", "Team workspace navigation"),
        ("/team/organization", "Team workspace navigation"),
        ("/team/organization-link", "Team workspace navigation"),
        ("/team/account-link", "Team workspace navigation"),
        ("/team/video/0123456789abcdef0123456789abcdef", "Team workspace navigation"),
        ("/team?team=0", "Team workspace navigation"),
        ("/help?team=1", "Team workspace navigation"),
        ("/help/requests?team=1", "Team workspace navigation"),
        ("/whats-new?team=1", "Team workspace navigation"),
        ("/whats-new/release-notes?team=1", "Team workspace navigation"),
        ("/operator/presets?team=1", "Team workspace navigation"),
        ("/operator/brand-kits?team=1", "Team workspace navigation"),
        ("/team/presets?team=1", "Team workspace navigation"),
        ("/operator", "Operator workspace"),
        ("/operator/staff-picks", "Operator workspace"),
        ("/operator/library?view=deleted", "Operator workspace"),
        ("/operator/live-events", "Operator workspace"),
        ("/operator/event-series", "Operator workspace"),
        ("/operator/showcases", "Operator workspace"),
        ("/operator/exhibitions", "Operator workspace"),
        ("/operator/analytics", "Operator workspace"),
        ("/operator/record", "Operator workspace"),
        ("/operator/brand-kits", "Operator workspace"),
        ("/operator/presets", "Operator workspace"),
        ("/team/presets", "Operator workspace"),
        ("/operator/integrations", "Operator workspace"),
        ("/operator/migration", "Operator workspace"),
        ("/operator/videos/0123456789abcdef0123456789abcdef", "Operator workspace"),
        ("/help", "Operator workspace"),
        ("/help/requests", "Operator workspace"),
        ("/whats-new", "Operator workspace"),
        ("/whats-new/release-notes", "Operator workspace"),
        ("/watch", "Watch"),
        ("/watch/picks", "Watch"),
        ("/watch/categories", "Watch"),
        ("/watch/channels", "Watch"),
        ("/watch/feed", "Watch"),
        ("/watch/later", "Watch"),
        ("/watch/liked", "Watch"),
        ("/watch/collections", "Watch"),
        ("/watch/groups", "Watch"),
        ("/account", "Watch"),
        ("/", "Watch"),
        ("/help?team=0", "Operator workspace"),
        ("/whats-new?team=true", "Operator workspace"),
        ("/help?team=1&team=0", "Team workspace navigation"),
        ("/help?team=0&team=1", "Operator workspace"),
        ("/operator/presets?team=1&team=0", "Team workspace navigation"),
        ("/operator/brand-kits?team=0&team=1", "Operator workspace"),
        ("/team/presets?team=1&team=0", "Team workspace navigation"),
        ("/team/presets?team=0&team=1", "Operator workspace"),
        ("http://127.0.0.1:8000/team?team=1", "Team workspace navigation"),
    ],
)
def test_expected_navigation_label_resolves_role_landmark(href, expected):
    assert expected_navigation_label(href) == expected


def test_assert_preserved_destination_checks_path_and_query_parameters():
    assert_preserved_destination(
        "http://127.0.0.1:8000/help?team=1",
        "http://127.0.0.1:8000/help?team=1",
        "Help center",
    )
    with pytest.raises(AssertionError, match="Help center redirected"):
        assert_preserved_destination(
            "http://127.0.0.1:8000/team",
            "http://127.0.0.1:8000/help?team=1",
            "Help center",
        )
    with pytest.raises(AssertionError, match="Help center did not preserve team=1"):
        assert_preserved_destination(
            "http://127.0.0.1:8000/help",
            "http://127.0.0.1:8000/help?team=1",
            "Help center",
        )
