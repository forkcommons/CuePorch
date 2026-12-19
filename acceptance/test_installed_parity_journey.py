"""Verify navigation landmark expectations for installed parity journeys."""

import pytest

from installed_parity_journey import expected_navigation_label


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/team", "Team workspace navigation"),
        ("/team/security", "Team workspace navigation"),
        ("/team/video/0123456789abcdef0123456789abcdef", "Team workspace navigation"),
        ("/help?team=1", "Team workspace navigation"),
        ("/help/requests?team=1", "Team workspace navigation"),
        ("/whats-new?team=1", "Team workspace navigation"),
        ("/whats-new/release-notes?team=1", "Team workspace navigation"),
        ("/operator/presets?team=1", "Team workspace navigation"),
        ("/operator/brand-kits?team=1", "Team workspace navigation"),
        ("/operator", "Operator workspace"),
        ("/operator/staff-picks", "Operator workspace"),
        ("/operator/library?view=deleted", "Operator workspace"),
        ("/operator/event-series", "Operator workspace"),
        ("/operator/showcases", "Operator workspace"),
        ("/operator/brand-kits", "Operator workspace"),
        ("/operator/presets", "Operator workspace"),
        ("/help", "Operator workspace"),
        ("/help/requests", "Operator workspace"),
        ("/whats-new", "Operator workspace"),
        ("/whats-new/release-notes", "Operator workspace"),
        ("/watch", "Watch"),
        ("/watch/picks", "Watch"),
        ("/watch/later", "Watch"),
        ("/watch/liked", "Watch"),
        ("/watch/collections", "Watch"),
        ("/watch/categories", "Watch"),
        ("/watch/channels", "Watch"),
        ("/watch/groups", "Watch"),
        ("/account", "Watch"),
        ("/", "Watch"),
        ("/help?team=0", "Operator workspace"),
        ("/whats-new?team=true", "Operator workspace"),
        ("http://127.0.0.1:8000/team?team=1", "Team workspace navigation"),
    ],
)
def test_expected_navigation_label_resolves_role_landmark(href, expected):
    assert expected_navigation_label(href) == expected
