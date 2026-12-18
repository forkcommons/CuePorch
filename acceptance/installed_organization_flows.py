"""Exercise organization claim, sign-in, account link and withdrawal on desktop."""

import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests
from playwright.sync_api import expect


MEMBER_PASSWORD = "synthetic organization member password"
TEAM_PASSWORD = "synthetic workspace account password"


def _primary_owner_headers(home, desktop_url):
    operator = json.loads((home / "operator.json").read_text(encoding="utf8"))["operator"]
    return {
        "Authorization": "Bearer " + desktop_url.split("#", 1)[1],
        "X-CuePorch-Operator": operator,
    }


def _team_account(base, headers, email, name, role, owner=False):
    invited = requests.post(
        base + "/api/team/invitations",
        headers=headers | {"X-CuePorch-Team": "1"},
        json={"email": email, "role": role, "send_email": False},
        timeout=10,
    )
    assert invited.status_code == 201, invited.text
    joined = requests.post(
        base + "/api/team/join",
        headers={"X-CuePorch-Team": "1"},
        json={
            "invitation": invited.json()["path"].split("#", 1)[1],
            "name": name,
            "password": TEAM_PASSWORD,
        },
        timeout=10,
    )
    assert joined.status_code == 201, joined.text
    if owner:
        promoted = requests.put(
            base + "/api/team/owner/" + joined.json()["id"],
            headers=headers | {"X-CuePorch-Team": "1"},
            json={"previous": None},
            timeout=10,
        )
        assert promoted.status_code == 204, promoted.text
    return joined.json()


def _sign_in_team(page, base, email):
    page.goto(base + "/team")
    expect(page.get_by_role("button", name="Sign in to team")).to_be_visible()
    page.get_by_label("Team email").fill(email)
    page.get_by_label("Password", exact=True).fill(TEAM_PASSWORD)
    page.get_by_role("button", name="Sign in to team").click()
    expect(page.get_by_text("Team account details", exact=True)).to_be_visible()


def _private_work(directory, title):
    media = b"installed organization-derived browser fixture"
    digest = hashlib.sha256(media).hexdigest()
    objects = directory / "collection" / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    (objects / digest).write_bytes(media)
    manifest_path = directory / "collection" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf8"))
    work = str(uuid4())
    manifest["works"].append({
        "id": work,
        "title": title,
        "provider": "fixture",
        "source_id": title,
        "source_url": "",
        "files": [{
            "role": "playback",
            "format": "mp4",
            "sha256": digest,
            "bytes": len(media),
        }],
    })
    manifest_path.write_text(json.dumps(manifest), encoding="utf8")
    return work


def check_desktop_organization_flows(browser, page, base, home, desktop_url):
    """Run the installed desktop organization browser journey on a fresh workspace."""
    home = Path(home)
    page.set_default_timeout(15000)
    page.goto(desktop_url)
    expect(page.get_by_role("heading", name="CuePorch", exact=True)).to_be_visible()
    expect(page.locator("#ready")).to_be_visible()

    page.get_by_text("Local organization", exact=True).click()
    expect(page.locator("#createOrganization")).to_be_visible()
    page.get_by_label("Organization name").fill("North Shore")
    page.get_by_role("button", name="Create organization").click()
    expect(page.locator("#organizationName")).to_have_text("North Shore")

    page.get_by_label("Member name").fill("Sam")
    page.get_by_role("button", name="Create invitation").click()
    expect(page.locator("#organizationInvitation")).to_be_visible()
    invitation = page.locator("#organizationInvitationLink").input_value()
    assert "/organization/join#" in invitation

    claim_context = browser.new_context()
    claim = claim_context.new_page()
    claim.set_default_timeout(15000)
    owner_context = browser.new_context()
    owner_page = owner_context.new_page()
    owner_page.set_default_timeout(15000)
    try:
        claim.goto(invitation)
        expect(claim.locator("#joinHeading")).to_have_text("Claim organization membership")
        claim.get_by_label("Your name").fill("Sam")
        claim.get_by_label("Sign-in name").fill("sam")
        claim.get_by_label("Password", exact=True).fill(MEMBER_PASSWORD)
        claim.get_by_label("Confirm password").fill(MEMBER_PASSWORD)
        claim.get_by_role("button", name="Claim on this device").click()
        expect(claim.get_by_text("You are on the member roster.")).to_be_visible()
        expect(claim.locator("#joinOrganization")).to_have_text("North Shore")

        claim.get_by_role("link", name="Open organization sign-in").click()
        claim.get_by_label("Sign-in name").fill("sam")
        claim.get_by_label("Password", exact=True).fill(MEMBER_PASSWORD)
        claim.get_by_role("button", name="Sign in to the organization").click()
        expect(claim.locator("#organizationMemberView")).to_be_visible()
        expect(claim.locator("#organizationMemberName")).to_have_text("Sam")
        expect(claim.locator("#organizationMemberOrganization")).to_have_text("North Shore")
        expect(claim.locator("#organizationMemberLogin")).to_have_text("sam")

        page.get_by_text("More workspaces on this computer", exact=True).click()
        page.get_by_label("New workspace name").fill("Studio")
        page.get_by_role("button", name="Create workspace").click()
        expect(page.get_by_role("button", name="Open Studio", exact=True)).to_be_visible()
        listed = requests.get(
            base + "/desktop/api/workspaces",
            headers=_primary_owner_headers(home, desktop_url),
            timeout=10,
        )
        listed.raise_for_status()
        workspace = next(
            item for item in listed.json()["workspaces"] if item["name"] == "Studio"
        )
        child_directory = home / "workspaces" / UUID(workspace["id"]).hex
        child_operator = json.loads(
            (child_directory / "operator.json").read_text(encoding="utf8")
        )["operator"]

        with page.expect_navigation(wait_until="load", timeout=60000):
            page.get_by_role("button", name="Open Studio", exact=True).click()
        child_url = urlsplit(page.url)
        child_base = child_url.scheme + "://" + child_url.netloc
        expect(page.locator("#ready")).to_be_visible()
        page.get_by_text("Local organization", exact=True).click()
        expect(page.locator("#organizationName")).to_have_text("North Shore")
        page.get_by_role("button", name="Add this workspace to the directory").click()
        expect(page.locator("#organizationCurrent")).to_have_text("This workspace is enrolled.")

        team_headers = {
            "Authorization": "Bearer " + child_operator,
            "X-CuePorch-Operator": child_operator,
        }
        _team_account(
            child_base, team_headers, "owner@example.test", "Workspace Owner", "admin", owner=True
        )
        _team_account(child_base, team_headers, "sam@example.test", "Sam", "viewer")

        _sign_in_team(claim, child_base, "sam@example.test")
        claim.goto(child_base + "/team/organization-link")
        expect(claim.locator("#organizationLinkReady")).to_be_visible()
        expect(claim.locator("#organizationLinkWorkspace")).to_have_text("Studio")
        expect(claim.locator("#organizationLinkAccount")).to_contain_text("Sam")
        expect(claim.locator("#organizationLinkOrganization")).to_have_text("North Shore")
        expect(claim.locator("#organizationLinkMember")).to_have_text("Sam")
        expect(claim.locator("#organizationLinkState")).to_contain_text("No link exists")
        claim.get_by_role("button", name="Link this workspace account").click()
        expect(claim.locator("#organizationLinkState")).to_contain_text(
            "Waiting for the workspace Owner to approve it."
        )

        _sign_in_team(owner_page, child_base, "owner@example.test")
        owner_page.goto(child_base + "/team/organization-link")
        expect(owner_page.locator("#organizationLinkOwner")).to_be_visible()
        expect(owner_page.locator("#organizationLinkApprovals")).to_contain_text("Sam")
        owner_page.get_by_role("button", name="Approve", exact=True).click()
        expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("updated")
        expect(owner_page.locator("#organizationLinkApprovals")).to_contain_text("Active since")
        expect(owner_page.get_by_role("button", name="Approve", exact=True)).to_have_count(0)

        private_title = "Installed organization private"
        private_work = _private_work(child_directory, private_title)
        owner_page.reload()
        expect(owner_page.locator("#organizationGrant")).to_be_visible()
        owner_page.select_option("#organizationGrantLink", index=0)
        owner_page.select_option("#organizationGrantWork", label=private_title)
        owner_page.get_by_role("button", name="Grant view access").click()
        expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("created")
        expect(owner_page.locator("#organizationGrantList")).to_contain_text(private_title)

        claim.reload()
        expect(claim.locator("#organizationLinkState")).to_contain_text("active")
        expect(claim.locator("#organizationLinkUnlink")).to_be_visible()
        expect(claim.locator("#organizationLinkOwner")).to_be_hidden()
        account = claim.request.get(child_base + "/api/team/account")
        assert account.ok, account.text
        assert account.json()["role"] == "viewer"
        library = claim.request.get(child_base + "/api/team/library")
        assert library.ok, library.text
        assert private_work in {item["id"] for item in library.json()["works"]}

        owner_page.get_by_role("button", name="Withdraw", exact=True).click()
        expect(owner_page.locator("#organizationLinkMessage")).to_contain_text("withdrawn")
        expect(owner_page.get_by_role("button", name="Withdraw", exact=True)).to_have_count(0)
        library = claim.request.get(child_base + "/api/team/library")
        assert library.ok, library.text
        assert private_work not in {item["id"] for item in library.json()["works"]}
        account = claim.request.get(child_base + "/api/team/account")
        assert account.ok, account.text
        assert account.json()["role"] == "viewer"
        claim.reload()
        expect(claim.locator("#organizationLinkState")).to_contain_text("active")

        return {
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
    finally:
        owner_context.close()
        claim_context.close()
