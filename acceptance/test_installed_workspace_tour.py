"""Verify installed workspace-tour contracts and setup payloads without a browser."""

import ast
from datetime import datetime, timezone
import json
from pathlib import Path
import re

import pytest

from installed_workspace_tour import (
    LIVE_STUDIO_TOUR_STEPS,
    REVIEW_PASSWORD,
    REVIEW_TOUR_STEPS,
    VIDEO_DETAILS_TOUR_STEPS,
    live_event_payload,
    prepare_workspace_tour,
    review_link_payload,
)


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"
CASES = (
    ("video_details.html", VIDEO_DETAILS_TOUR_STEPS, "videoDetails"),
    ("review.html", REVIEW_TOUR_STEPS, None),
    ("record_studio.html", LIVE_STUDIO_TOUR_STEPS, "recordStudio"),
)


def read_template(name):
    return (TEMPLATES / name).read_text(encoding="utf8")


def main_block(markup):
    match = re.search(r"(<main\b[^>]*>)(.*?)</main>", markup, re.S)
    assert match, "template does not declare a main workspace region"
    return match.group(1), match.group(2)


def template_tour_steps(markup):
    block = re.search(r"{% set tour_steps = \[(.*?)\]\s*%}", markup, re.S)
    assert block, "template does not declare tour_steps"
    return ast.literal_eval("[" + block.group(1) + "]")


@pytest.mark.parametrize(("template_name", "steps", "_main_id"), CASES)
def test_tour_steps_match_template_definitions_and_main_anchors(template_name, steps, _main_id):
    markup = read_template(template_name)
    parsed = template_tour_steps(markup)
    assert [(anchor, title) for anchor, title, _ in parsed] == list(steps)
    assert all(instruction.strip() for _, _, instruction in parsed)
    _opening, body = main_block(markup)
    for anchor, _title in steps:
        element_id = anchor[1:]
        assert body.count(f'id="{element_id}"') == 1, (
            f"{template_name} must render {anchor} exactly once inside <main>"
        )


@pytest.mark.parametrize(("template_name", "steps", "main_id"), CASES)
def test_workspace_tour_include_is_main_scoped_and_gated(template_name, steps, main_id):
    opening, body = main_block(read_template(template_name))
    include = '{% include "workspace_tour.html" %}'
    assert body.count(include) == 1
    include_at = body.index(include)
    if template_name == "video_details.html":
        assert main_id == "videoDetails"
        assert "hidden" in opening
        assert "{% if " not in body[:include_at]
    elif template_name == "review.html":
        gate = "{% elif selected %}"
        locked = "{% if locked %}"
        gate_at = body.index(gate)
        assert body.index(locked) < gate_at < include_at
        assert "{% endif %}" not in body[gate_at + len(gate):include_at]
        assert 'name="password"' in body[:gate_at]
    else:
        gate = "{% if broadcast_endpoint %}"
        gate_at = body.index(gate)
        assert main_id == "recordStudio"
        assert "hidden" in opening
        assert gate_at < include_at
        assert "{% endif %}" not in body[gate_at + len(gate):include_at]
        workspace_at = body.index('<div class="video-workspace">')
        assert "{% endif %}" in body[include_at:workspace_at]
    assert len(steps) == len(template_tour_steps(read_template(template_name)))


def test_workspace_tour_markup_and_script_expose_runtime_controls():
    markup = read_template("workspace_tour.html")
    for fragment in (
        "data-tour-toggle",
        'aria-controls="workspaceTourMark"',
        "Take a tour",
        "data-tour-steps",
        'data-tour-anchor="{{ anchor }}"',
        'data-tour-title="{{ label }}"',
        'id="workspaceTourMark"',
        'id="workspaceTourProgress"',
        "data-tour-heading",
        'tabindex="-1"',
        "data-tour-back",
        "data-tour-next",
        "data-tour-close",
        "/static/ui/workspace_tour.js",
    ):
        assert fragment in markup, fragment
    script = (ROOT / "ui" / "workspace_tour.ts").read_text(encoding="utf8")
    for fragment in (
        'tour.closest("main")',
        "workspace-tour-highlight",
        'anchor.insertAdjacentElement("afterend", panel)',
        "heading.focus",
        'next.textContent = position + 1 === steps.length ? "Finish" : "Next"',
        'template.content.querySelectorAll<HTMLElement>("[data-tour-anchor]")',
    ):
        assert fragment in script, fragment


def test_live_event_payload_is_json_serializable_and_scheduled_from_now():
    now = datetime(2026, 12, 18, 23, 45, tzinfo=timezone.utc)
    payload = live_event_payload(now, "abc12345")
    assert json.loads(json.dumps(payload)) == payload
    assert payload == {
        "title": "Installed tour production abc12345",
        "slug": "installed-tour-abc12345",
        "type": "live",
        "latency": "standard",
        "visibility": "private",
        "save_replay": False,
        "dvr_seconds": 120,
        "schedule": {
            "timezone": "UTC",
            "repeat": "none",
            "start": "2026-12-18T23:55",
            "end": "2026-12-19T00:10",
        },
    }


def test_review_link_payload_is_password_protected_and_commentable():
    payload = review_link_payload("abc12345")
    assert json.loads(json.dumps(payload)) == payload
    assert payload == {
        "name": "Installed workspace tour abc12345",
        "password": REVIEW_PASSWORD,
        "allow_comment": True,
    }
    assert REVIEW_PASSWORD.strip()


class FakeResponse:
    def __init__(self, status_code, payload=None, text=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if text is None else text

    def json(self):
        return self._payload


def test_prepare_workspace_tour_posts_serialized_setup_payloads():
    now = datetime(2026, 12, 18, 23, 45, tzinfo=timezone.utc)
    auth = {"Authorization": "Bearer operator-secret"}
    calls = []
    responses = [
        FakeResponse(201, {"id": "production-1", "occurrences": [{"id": "occurrence-1"}]}),
        FakeResponse(201, {"id": "link-1", "path": "/review/token"}),
    ]

    def post(url, *, headers, timeout, json):
        calls.append(dict(url=url, headers=headers, timeout=timeout, payload=json))
        return responses.pop(0)

    result = prepare_workspace_tour(
        "http://127.0.0.1:8765", auth, "work-123", post=post, now=now, nonce="abc12345",
    )
    assert result == {
        "production": {"id": "production-1", "occurrences": [{"id": "occurrence-1"}]},
        "occurrence": "occurrence-1",
        "review_password": REVIEW_PASSWORD,
        "review_path": "/review/token",
    }
    assert calls == [
        {
            "url": "http://127.0.0.1:8765/api/live-events",
            "headers": auth,
            "timeout": 10,
            "payload": {
                "title": "Installed tour production abc12345",
                "slug": "installed-tour-abc12345",
                "type": "live",
                "latency": "standard",
                "visibility": "private",
                "save_replay": False,
                "dvr_seconds": 120,
                "schedule": {
                    "timezone": "UTC",
                    "repeat": "none",
                    "start": "2026-12-18T23:55",
                    "end": "2026-12-19T00:10",
                },
            },
        },
        {
            "url": "http://127.0.0.1:8765/api/library/work/work-123/review-links",
            "headers": auth,
            "timeout": 10,
            "payload": {
                "name": "Installed workspace tour abc12345",
                "password": REVIEW_PASSWORD,
                "allow_comment": True,
            },
        },
    ]
    assert json.loads(json.dumps(calls[0]["payload"])) == calls[0]["payload"]
    assert json.loads(json.dumps(calls[1]["payload"])) == calls[1]["payload"]


def test_prepare_workspace_tour_rejects_unexpected_status_codes():
    auth = {"Authorization": "Bearer operator-secret"}
    calls = []

    def live_failure(url, *, headers, timeout, json):
        calls.append(url)
        return FakeResponse(500, {}, text="live event rejected")

    with pytest.raises(AssertionError, match="live event rejected"):
        prepare_workspace_tour(
            "http://127.0.0.1:8765", auth, "work-123", post=live_failure, nonce="abc12345",
        )
    assert calls == ["http://127.0.0.1:8765/api/live-events"]

    calls = []

    def review_failure(url, *, headers, timeout, json):
        calls.append(url)
        if url.endswith("/api/live-events"):
            return FakeResponse(201, {"occurrences": [{"id": "occurrence-1"}]})
        return FakeResponse(409, {}, text="review link refused")

    with pytest.raises(AssertionError, match="review link refused"):
        prepare_workspace_tour(
            "http://127.0.0.1:8765", auth, "work-123", post=review_failure, nonce="abc12345",
        )
    assert calls == [
        "http://127.0.0.1:8765/api/live-events",
        "http://127.0.0.1:8765/api/library/work/work-123/review-links",
    ]
