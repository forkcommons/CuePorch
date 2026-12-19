"""Exercise the installed workspace tours, including the locked-review gate."""

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import requests
from playwright.sync_api import expect


REVIEW_PASSWORD = "Installed workspace tour review password"
LIVE_EVENT_LEAD = timedelta(minutes=10)
LIVE_EVENT_DURATION = timedelta(minutes=15)
LIVE_EVENT_TIME_FORMAT = "%Y-%m-%dT%H:%M"
VIDEO_DETAILS_TOUR_STEPS = (
    ("#previewTitle", "Preview the video"),
    ("#videoMetaTitle", "Describe the video"),
    ("#videoReviewLinks", "Share for review"),
)
REVIEW_TOUR_STEPS = (
    ("#reviewTourPlayer", "Play the selected version"),
    ("#reviewPlayerControls", "Inspect a moment"),
    ("#reviewTourFeedback", "Find feedback"),
)
LIVE_STUDIO_TOUR_STEPS = (
    ("#recordSources", "Connect your sources"),
    ("#studioScenes", "Prepare scenes and graphics"),
    ("#recordProductionMode", "Choose a production mode"),
)


def live_event_payload(now, nonce):
    """Build the scheduled Live Studio production payload for the tour check."""
    start = now + LIVE_EVENT_LEAD
    end = start + LIVE_EVENT_DURATION
    return dict(
        title=f"Installed tour production {nonce}",
        slug=f"installed-tour-{nonce}",
        type="live",
        latency="standard",
        visibility="private",
        save_replay=False,
        dvr_seconds=120,
        schedule=dict(
            timezone="UTC",
            repeat="none",
            start=start.strftime(LIVE_EVENT_TIME_FORMAT),
            end=end.strftime(LIVE_EVENT_TIME_FORMAT),
        ),
    )


def review_link_payload(nonce, password=REVIEW_PASSWORD):
    """Build the password-protected, commenting review-link payload."""
    return dict(
        name=f"Installed workspace tour {nonce}",
        password=password,
        allow_comment=True,
    )


def prepare_workspace_tour(base, auth, work, *, post=requests.post, now=None, nonce=None):
    """Create the live production and protected review link used by the tour checks."""
    nonce = nonce or uuid4().hex[:8]
    now = now or datetime.now(timezone.utc)
    event = post(
        base + "/api/live-events",
        headers=auth,
        timeout=10,
        json=live_event_payload(now, nonce),
    )
    assert event.status_code == 201, event.text
    production = event.json()
    occurrence = production["occurrences"][0]["id"]
    review = post(
        base + f"/api/library/work/{work}/review-links",
        headers=auth,
        timeout=10,
        json=review_link_payload(nonce),
    )
    assert review.status_code == 201, review.text
    return dict(
        production=production,
        occurrence=occurrence,
        review_password=REVIEW_PASSWORD,
        review_path=review.json()["path"],
    )


def check_tour(page, steps):
    """Walk one workspace tour from keyboard entry through dismiss and finish."""
    open_tour = page.get_by_role("button", name="Take a tour")
    progress = page.locator("#workspaceTourProgress")
    mark = page.locator("#workspaceTourMark")

    def step(position):
        anchor, title = steps[position - 1]
        expect(page.locator(f"{anchor}.workspace-tour-highlight + #workspaceTourMark")).to_be_visible()
        expect(mark.get_by_role("heading", name=title, exact=True)).to_be_focused()
        expect(progress).to_have_text(f"Step {position} of {len(steps)}")

    expect(open_tour).to_be_visible()
    expect(mark).to_be_hidden()
    open_tour.focus()
    page.keyboard.press("Enter")
    step(1)
    expect(mark.get_by_role("button", name="Back")).to_be_disabled()
    mark.get_by_role("button", name="Next").click()
    step(2)
    mark.get_by_role("button", name="Back").click()
    step(1)
    page.keyboard.press("Escape")
    expect(open_tour).to_be_focused()
    expect(mark).to_be_hidden()
    expect(page.locator(".workspace-tour-highlight")).to_have_count(0)
    open_tour.click()
    step(1)
    for position in range(2, len(steps) + 1):
        mark.get_by_role("button", name="Next").click()
        step(position)
    mark.get_by_role("button", name="Finish").click()
    expect(open_tour).to_be_focused()
    expect(mark).to_be_hidden()


def check_workspace_tour(browser, base, auth, work):
    """Verify installed details, protected-review and Live Studio tours."""
    token = auth["Authorization"].split(" ", 1)[1]
    setup = prepare_workspace_tour(base, auth, work)
    production = setup["production"]
    occurrence = setup["occurrence"]
    review_password = setup["review_password"]
    review_path = setup["review_path"]

    with browser.new_context() as operator, browser.new_context(viewport={"width": 1366, "height": 900}) as visitor:
        operator.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")

        details = operator.new_page()
        details.set_default_timeout(15000)
        response = details.goto(base + f"/operator/videos/{work}")
        assert response and response.ok, f"Video details returned {response.status if response else None}"
        expect(details.locator("#videoDetails")).to_be_visible()
        check_tour(details, VIDEO_DETAILS_TOUR_STEPS)

        studio = operator.new_page()
        studio.set_default_timeout(15000)
        response = studio.goto(base + f"/operator/live-events/{production['id']}/{occurrence}/studio")
        assert response and response.ok, f"Live Studio returned {response.status if response else None}"
        expect(studio.locator("#recordStudio")).to_be_visible()
        check_tour(studio, LIVE_STUDIO_TOUR_STEPS)
        assert studio.locator("#browserProductionMode").input_value() == "broadcast"

        guest = visitor.new_page()
        guest.set_default_timeout(15000)
        response = guest.goto(base + review_path)
        assert response and response.ok, f"Review page returned {response.status if response else None}"
        expect(guest.get_by_label("Review password")).to_be_visible()
        expect(guest.get_by_role("button", name="Take a tour")).to_have_count(0)
        guest.get_by_label("Review password").fill(review_password)
        guest.get_by_role("button", name="Open review").click()
        expect(guest.locator("#reviewTourPlayer")).to_be_visible()
        check_tour(guest, REVIEW_TOUR_STEPS)

    return dict(
        video_details_tour=True,
        live_studio_tour=True,
        review_tour_requires_unlock=True,
        browser_production_mode="broadcast",
    )
