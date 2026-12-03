"""Recover a Vimeo event whose schedule cannot be translated automatically."""

from playwright.sync_api import expect


def check_vimeo_event_reconstruction(page, origin, auth):
    page.goto(origin + "/operator/migration")
    unsupported = page.locator("details").filter(has=page.get_by_text("No past streams", exact=False))
    expect(unsupported).to_have_count(1)
    unsupported.locator("summary").click()
    unsupported.get_by_role("link", name="Set up in Live Events").click()
    form = page.locator("#newEventForm")
    expect(form.locator('[name="title"]')).to_have_value("No past streams")
    expect(form.locator('[name="description"]')).to_have_value("Archive open house")
    expect(form.locator('[name="chat"]')).not_to_be_checked()
    expect(form.locator('[name="dvr_seconds"]')).to_have_value("0")
    expect(form.locator('[name="start"]')).to_have_value("")
    expect(form.locator('[name="end"]')).to_have_value("")
    expect(form.get_by_text("Enter a start and end time", exact=False)).to_be_visible()
    form.get_by_role("button", name="Save event", exact=True).click()
    assert not form.locator('[name="start"]').evaluate("(field) => field.validity.valid")
    form.locator('[name="start"]').fill("2030-01-25T10:00")
    form.locator('[name="end"]').fill("2030-01-25T11:00")
    with page.expect_response(lambda response: response.request.method == "POST"
                              and response.url.endswith("/api/live-events")) as saved:
        form.get_by_role("button", name="Save event", exact=True).click()
    assert saved.value.status == 201, saved.value.text()
    recovered = saved.value.json()
    assert recovered["event"]["visibility"] == "private" and recovered["embed"] is None
    assert page.request.get(origin + recovered["watch"]).status == 404
    archive = page.request.get(origin + "/api/migration", headers=auth).json()["live_event_archives"]
    assert next(item for item in archive if item["source_id"] == "802")["target"] == recovered["id"]
    return dict(unsupported_rule_requires_dates=True, provider_settings_preserved=True,
                mapped_to_original_event=True, anonymous_playback_denied=True)
