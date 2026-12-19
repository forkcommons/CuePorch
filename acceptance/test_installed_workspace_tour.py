"""Verify installed workspace-tour steps match the rendered UI contracts."""

from pathlib import Path

from installed_workspace_tour import (
    LIVE_STUDIO_TOUR_STEPS,
    REVIEW_TOUR_STEPS,
    VIDEO_DETAILS_TOUR_STEPS,
    check_tour,
    check_workspace_tour,
)


TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
CASES = (
    ("video_details.html", VIDEO_DETAILS_TOUR_STEPS, 3),
    ("review.html", REVIEW_TOUR_STEPS, 3),
    ("record_studio.html", LIVE_STUDIO_TOUR_STEPS, 3),
)


def test_installed_workspace_tour_entry_points_are_importable():
    assert callable(check_tour)
    assert callable(check_workspace_tour)


def test_tour_steps_are_unique_and_complete():
    for template, steps, expected_count in CASES:
        assert len(steps) == expected_count, template
        anchors = [anchor for anchor, _ in steps]
        titles = [title for _, title in steps]
        assert len(set(anchors)) == len(anchors), template
        assert len(set(titles)) == len(titles), template
        assert all(anchor.startswith("#") and len(anchor) > 1 for anchor in anchors), template
        assert all(title.strip() for title in titles), template


def test_tour_steps_match_template_step_definitions():
    for template, steps, _ in CASES:
        markup = (TEMPLATES / template).read_text(encoding="utf8")
        for anchor, title in steps:
            assert f'id="{anchor[1:]}"' in markup, f"{template} is missing {anchor}"
            assert f'("{anchor}", "{title}"' in markup, f"{template} does not declare {anchor} {title!r}"
