"""Exercise the installed workspace tours, including the locked-review gate."""

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import requests
from playwright.sync_api import expect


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


def check_tour(page, steps):
    """Walk one workspace tour from keyboard entry through dismiss and finish."""
    open_tour = page.get_by_role("button", name="Take a tour")
    progress = page.locator("#workspaceTourProgress")
    mark = page.locator("#workspaceTourMark")

    def step(position):
        anchor, title = steps[position - 1]
        expect(page.locator(f"{anchor}.workspace-tour-highlight + #workspaceTourMark")).to_be_visible()
        expect(mark.get_by_role("heading", name=title)).to_be_focused()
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
    now = datetime.now(timezone.utc)
    event = requests.post(
        base + "/api/live-events",
        headers=auth,
        timeout=10,
        json=dict(
            title=f"Installed tour production {uuid4().hex[:8]}",
            slug=f"installed-tour-{uuid4().hex[:8]}",
            type="live",
            latency="standard",
            visibility="private",
            save_replay=False,
            dvr_seconds=120,
            schedule=dict(
                timezone="UTC",
                repeat="none",
                start=(now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M"),
                end=(now + timedelta(minutes=25)).strftime("%Y-%m-%dT%H:%M"),
            ),
        ),
    )
    assert event.status_code == 201, event.text
    production = event.json()
    occurrence = production["occurrences"][0]["id"]

    review_password = "Installed workspace tour review password"
    review = requests.post(
        base + f"/api/library/work/{work}/review-links",
        headers=auth,
        timeout=10,
        json=dict(
            name=f"Installed workspace tour {uuid4().hex[:8]}",
            password=review_password,
            allow_comment=True,
        ),
    )
    assert review.status_code == 201, review.text
    review_path = review.json()["path"]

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
