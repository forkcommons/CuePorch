"""Delegated team comments through the normal membership and player screens."""

from uuid import uuid4

from playwright.sync_api import expect
import requests

from installed_versions import generate_replacement
from test_review_rating_source import review_station, upload


def test_team_comment_grants_and_revocation(review_station, tmp_path):
    base, auth, manager, browser, _ = review_station
    team = {"X-CuePorch-Team": "1"}
    editor = team | {"Authorization": "Bearer team-session"}
    clip = generate_replacement(tmp_path / "clip.mp4", width=320, seconds=4)

    def admin(method, path, expected, body):
        response = requests.request(method, base + path, headers=auth | team, json=body, timeout=15)
        assert response.status_code == expected, response.text
        return response

    def folder(name, parent=None):
        return admin("POST", "/api/library/folders", 201,
                     {"name": name, "parent": parent, "color": "#3266aa"}).json()["id"]

    first = folder("First branch")
    second = folder("Second branch")
    child = folder("Screenings", second)
    a, b = (upload(base, auth, clip, title) for title in ("First private cut", "Second private cut"))
    for work, target in ((a, first), (b, child)):
        admin("PUT", "/api/library/placement", 204, {"works": [work], "folder": target})

    def join(context, role, name):
        email = f"{name.lower()}-{uuid4().hex[:8]}@example.test"
        invitation = admin("POST", "/api/team/invitations", 201, {"email": email, "role": role}).json()
        page = context.new_page()
        page.goto(base + invitation["path"])
        page.get_by_label("Display name").fill(name)
        page.get_by_label("Choose a password").fill("Private team fixture password")
        page.get_by_role("button", name="Join team").click()
        expect(page.locator("#teamIdentity")).to_contain_text(name)
        account = context.request.get(base + "/api/team/account").json()
        return page, account["id"]

    with browser.new_context() as viewer, browser.new_context() as contributor, browser.new_context() as guest:
        viewer_page, viewer_id = join(viewer, "viewer", "Val")
        contributor_page, contributor_id = join(contributor, "contributor", "Cam")
        manager.goto(base + "/team/members")
        manager.locator("#teamMemberList li").filter(has_text="Val").get_by_role(
            "button", name="Manage media access"
        ).click()
        manager.get_by_label("Video", exact=True).select_option(a)
        manager.get_by_label("Video permission").select_option(label="Can comment")
        manager.get_by_role("button", name="Share video", exact=True).click()
        expect(manager.locator("#teamMembersStatus")).to_have_text("Video shared.")
        expect(manager.get_by_label("Permission for First private cut")).to_have_value("comment")

        groups = manager.locator("#teamGroupForm")
        groups.get_by_label("Group name").fill("Screening readers")
        groups.get_by_role("checkbox", name="Val", exact=False).check()
        groups.get_by_label("Second branch", exact=True).select_option(label="Can comment")
        groups.get_by_role("button", name="Save group").click()
        expect(manager.locator("#teamMembersStatus")).to_have_text("Group saved.")
        expect(groups.get_by_label("Group name")).to_have_value("Screening readers")
        expect(groups.get_by_label("Second branch", exact=True)).to_have_value("comment")

        direct_folder = f"/api/team/members/{contributor_id}/folders/{second}"
        admin("PUT", direct_folder, 204, {"permission": "comment"})
        viewer_page.reload()
        viewer_page.get_by_role("link", name="First private cut", exact=True).click()
        expect(viewer_page.get_by_role("heading", name="Team comments")).to_be_visible()
        viewer_page.wait_for_function("document.querySelector('video').videoWidth === 320")
        a_comments = viewer_page.locator("#teamComments").get_attribute("data-comments")
        viewer_page.locator("video").evaluate("video => { video.currentTime = 1.5; }")
        viewer_page.get_by_role("textbox", name="Comment").fill("First branch private note")
        viewer_page.get_by_role("button", name="Post comment").click()
        expect(viewer_page.locator("#teamCommentThreads")).to_contain_text("First branch private note")
        first_response = viewer.request.get(base + a_comments)
        assert first_response.ok and "no-store" in first_response.headers["cache-control"]
        first_note, = first_response.json()["comments"]
        assert first_note["author"] == "Val" and first_note["seconds"] == 1.5
        assert viewer.request.get(base + a_comments.rsplit("/", 1)[0] + "/" + "0" * 64).status == 409
        assert guest.request.get(base + a_comments).status == 401
        assert contributor.request.get(base + a_comments).status == 404
        assert contributor.request.post(base + a_comments, headers=team, data={
            "body": "Cross-folder write", "seconds": 0,
        }).status == 404
        assert viewer.request.post(base + a_comments, headers=team | {"Origin": "https://other.example"},
                                   data={"body": "Cross-site write", "seconds": 0}).status == 403

        contributor_page.reload()
        expect(contributor_page.get_by_role("link", name="First private cut")).to_have_count(0)
        contributor_page.get_by_role("link", name="Second private cut", exact=True).click()
        expect(contributor_page.get_by_role("link", name="Edit video details")).to_have_count(0)
        b_comments = contributor_page.locator("#teamComments").get_attribute("data-comments")
        assert contributor.request.post(base + b_comments, headers=team, data={
            "body": "Reply in the wrong folder", "parent": first_note["id"],
        }).status == 404
        assert contributor.request.put(base + f"/api/library/work/{b}/details", headers=editor, data={
            "title": "Forbidden title",
        }).status == 404
        assert contributor.request.put(base + "/api/team/folders/placement", headers=editor, data={
            "works": [b], "folder": first,
        }).status == 404
        assert contributor.request.put(base + direct_folder, headers=team, data={"permission": "manage"}).status == 403
        assert contributor.request.get(base + f"/api/team/video/{b}/analytics", headers=editor).status == 404

        viewer_page.goto(base + "/team")
        viewer_page.get_by_role("link", name="Second private cut", exact=True).click()
        viewer_page.get_by_role("textbox", name="Comment").fill("Group note")
        viewer_page.get_by_role("button", name="Post comment").click()
        expect(viewer_page.locator("#teamCommentThreads")).to_contain_text("Group note")
        contributor_page.reload()
        contributor_page.get_by_role("button", name="Reply", exact=True).click()
        contributor_page.get_by_role("textbox", name="Comment").fill("Direct folder reply")
        contributor_page.get_by_role("button", name="Post reply").click()
        expect(contributor_page.locator("#teamCommentThreads")).to_contain_text("Direct folder reply")
        assert [(note["author"], note["body"]) for note in viewer.request.get(base + b_comments).json()["comments"]] == [
            ("Val", "Group note"), ("Cam", "Direct folder reply"),
        ]

        review = admin("POST", f"/api/library/work/{a}/review-links", 201, {"name": "Recipient review"}).json()
        cut = a_comments.rsplit("/", 1)[1]
        recipient = guest.request.get(base + review["path"] + "/feedback/" + cut)
        assert recipient.ok and recipient.json()["comments"] == []
        assert guest.request.get(base + f"/review/team:{a}/feedback/{cut}").status == 404
        assert guest.request.get(base + f"/watch/work/{a}").status == 404

        groups.get_by_label("Second branch", exact=True).select_option(label="Can view")
        groups.get_by_role("button", name="Save group").click()
        expect(manager.locator("#teamMembersStatus")).to_have_text("Group saved.")
        viewer_page.get_by_role("textbox", name="Comment").fill("Stale post")
        viewer_page.get_by_role("button", name="Post comment").click()
        expect(viewer_page.get_by_role("status")).to_have_text("Team comments are unavailable.")
        expect(viewer_page.locator("#teamCommentThreads")).to_be_empty()
        assert viewer.request.get(base + b_comments).status == 404
        viewer_page.reload()
        expect(viewer_page.get_by_role("heading", name="Team comments")).to_have_count(0)
        viewer_page.wait_for_function("document.querySelector('video').videoWidth === 320")

        admin("PUT", direct_folder, 204, {"permission": "edit"})
        contributor_page.reload()
        expect(contributor_page.get_by_role("link", name="Edit video details")).to_be_visible()
        expect(contributor_page.locator("#teamCommentThreads")).to_contain_text("Direct folder reply")
        admin("DELETE", direct_folder, 204, {})
        assert contributor.request.get(base + b_comments).status == 404
        assert contributor.request.get(base + f"/team/video/{b}/media").status == 404

        admin("DELETE", f"/api/team/members/{viewer_id}/works/{a}", 204, {})
        assert viewer.request.get(base + a_comments).status == 404
        assert viewer.request.get(base + f"/team/video/{a}/media").status == 404
