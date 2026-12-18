"""Installed desktop browser journey for organization claim, sign-in, link and withdraw."""

from playwright.sync_api import expect, sync_playwright

from browser import chromium
from installed_organization_flows import check_desktop_organization_flows
from test_desktop_worker_lifecycle import launch_desktop


def test_installed_desktop_organization_claim_sign_in_link_and_withdraw(tmp_path):
    home = tmp_path / "primary"
    with launch_desktop(home) as (base, url, _headers):
        with sync_playwright() as playwright, chromium(playwright) as browser:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.goto(url)
            page.get_by_label("Institution name").fill("Primary station")
            page.get_by_role("button", name="Save setup").click()
            expect(page.get_by_role("status")).to_have_text("Setup saved.")

            result = check_desktop_organization_flows(browser, page, base, home, url)

            assert result == {
                "organization_claim_browser": True,
                "organization_sign_in_browser": True,
                "organization_enrollment_browser": True,
                "account_link_proposed_browser": True,
                "account_link_owner_approved_browser": True,
                "derived_view_grant_created_browser": True,
                "derived_view_grant_withdrawn_browser": True,
                "workspace_role_after_withdraw": "viewer",
                "derived_view_removed_after_withdraw": True,
            }
