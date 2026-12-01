"""More videos authoring and viewer rights through the source application."""

from contextlib import ExitStack
import io
import json
import secrets
import uuid

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from cueporch import dump
from institution import create_app
from test_drive_import import QuietHandler, service_worker
from test_library_recording_audio import make_fixture


def test_more_videos_sources_and_revocation(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *_: None)
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    dump(root / "manifest.json", dict(institution="station", schema=1, works=[]))
    token = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + token}
    viewer_marker = {"X-CuePorch-Viewer": "1"}
    app = create_app(root, tmp_path / "workspace.sqlite", token, "station")
    client = app.test_client()
    source = tmp_path / "tiny.mp4"
    make_fixture(source)
    clip = source.read_bytes()
    public = dict(visibility="public", embed="anywhere", domains=[], download=False)
    private = dict(visibility="private", embed="disabled", domains=[], download=False)

    def api(method, path, status=200, **kwargs):
        response = client.open(path, method=method, headers=auth, **kwargs)
        assert response.status_code == status, response.get_data(as_text=True)
        return response.json

    def upload(title, access):
        return api("POST", "/api/library/uploads", 201, data={
            "file": (io.BytesIO(clip), title + ".mp4"), "upload_id": str(uuid.uuid4()), "privacy": json.dumps(access),
        })["id"]

    def showcase(name, visibility, members):
        original = api("POST", "/api/showcases", 201)
        return api("PUT", "/api/showcases/" + original["id"], json=dict(
            slug=name, revision=original["revision"],
            settings=original["settings"] | dict(title=name, visibility=visibility, videos=members),
        ))

    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        work = upload("Program", public)
        a, b, c, d = (upload(title, public) for title in ("First pick", "Second pick", "Third pick", "Fourth pick"))
        hidden = upload("Private archive", private)
        curated = showcase("public-showcase", "public", [work, hidden, b, a, c, d])
        unlisted = showcase("private-showcase", "private", [b])
        endpoint = f"/api/library/work/{work}/presentation"
        assert [item["id"] for item in api("GET", endpoint)["public_videos"]] == [a, d, b, c]
        signed_out = api("GET", endpoint)["more_sources"]
        assert not signed_out["likes_signed_in"] and not signed_out["liked_videos"]
        assert [x["id"] for x in signed_out["showcases"]] == [curated["id"]]

        server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
        cleanup.enter_context(service_worker(server))
        playwright = cleanup.enter_context(sync_playwright())
        browser = cleanup.enter_context(chromium(playwright))
        base = f"http://127.0.0.1:{server.server_port}"

        def viewer(name, liked):
            context = cleanup.enter_context(browser.new_context())
            signup = context.request.post(base + "/api/viewer/signup", headers=viewer_marker, data=dict(
                name=name, email=f"{name}@example.test", password="an independent password",
            ))
            assert signup.status == 201, signup.text()
            result = context.request.put(base + f"/api/viewer/likes/work/{liked}", headers=viewer_marker, data={})
            assert result.ok, result.text()
            return context

        first = viewer("first", a)
        second = viewer("second", b)
        for actor, liked in ((first, a), (second, b)):
            options = actor.request.get(base + endpoint, headers=auth)
            assert options.ok and "no-store" in options.headers["cache-control"]
            [entry] = options.json()["more_sources"]["liked_videos"]
            assert entry["id"] == liked and set(entry) == {"id", "title"}

        def save_with(actor, ending, status):
            previous = api("GET", endpoint)
            result = actor.request.put(base + endpoint, headers=auth, data=dict(
                version=previous["version"], previous=previous["settings"], cards=[], ending=ending,
            ))
            assert result.status == status, result.text()
            return result

        save_with(second, dict(mode="more", source="likes", videos=[a], account="first"), 422)
        save_with(second, dict(mode="more", source="my", videos=[a, b, c, d]), 422)
        save_with(second, dict(mode="more", source="showcase", showcase=unlisted["id"]), 422)
        first.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(token)})")
        editor = first.new_page()
        editor.goto(base + f"/operator/videos/{work}/interactivity")
        form = editor.locator("#presentationEditor")
        expect(form).to_be_visible()
        form.get_by_label("After playback").select_option("more")
        options = form.get_by_label("Video source")
        assert options.locator("option").all_text_contents() == ["My videos", "Likes", "Showcase videos"]
        expect(form.get_by_role("checkbox", name="Third pick")).to_be_visible()
        expect(form.get_by_role("checkbox", name="Private archive")).to_have_count(0)
        for title in ("First pick", "Second pick", "Third pick"):
            form.get_by_role("checkbox", name=title).check()
        expect(form.get_by_role("checkbox", name="Fourth pick")).to_be_disabled()
        options.select_option("likes")
        expect(form.get_by_role("checkbox", name="Second pick")).to_have_count(0)
        form.get_by_role("checkbox", name="First pick").check()
        form.get_by_role("button", name="Save cards and end screen").click()
        expect(editor.locator("#presentationStatus")).to_have_text("Cards and end screen saved.")

        guest = cleanup.enter_context(browser.new_context()).new_page()
        watch = base + f"/watch/work/{work}"

        def recommendations():
            response = guest.goto(watch)
            assert response.ok, response.text()
            video = guest.locator("video")
            guest.wait_for_function("document.querySelector('video')?.readyState >= 1", timeout=8000)
            width = video.evaluate("""v => {
                v.muted = true;
                v.currentTime = v.duration - .15;
                void v.play().catch(() => {});
                return v.videoWidth;
            }""")
            assert width == 160
            ending = guest.get_by_role("region", name="End screen")
            expect(ending).to_be_visible()
            return ending.get_by_role("link").all_text_contents()

        assert recommendations() == ["First pick"]
        saved = api("GET", endpoint)["settings"]["ending"]
        assert saved["source"] == "likes" and set(saved) == {"mode", "source", "videos", "image"}
        assert "first@example.test" not in guest.content()
        api("PUT", f"/api/library/work/{a}/privacy", json=private)
        assert recommendations() == []
        api("PUT", f"/api/library/work/{a}/privacy", json=public)
        options.select_option("showcase")
        form.get_by_role("combobox", name="Showcase", exact=True).select_option(curated["id"])
        expect(form.locator("#endVideos li")).to_have_text(["Second pick", "First pick", "Third pick"])
        form.get_by_role("button", name="Save cards and end screen").click()
        expect(editor.locator("#presentationStatus")).to_have_text("Cards and end screen saved.")
        assert recommendations() == ["Second pick", "First pick", "Third pick"]

        api("PUT", f"/api/library/work/{b}/privacy", json=private)
        assert recommendations() == ["First pick", "Third pick", "Fourth pick"]
        assert guest.request.get(base + f"/watch/work/{b}").status == 404
        api("PUT", f"/api/showcases/{curated['id']}", json=dict(
            slug=curated["slug"], revision=curated["revision"],
            settings=curated["settings"] | dict(visibility="private"),
        ))
        assert recommendations() == []

        save_with(second, dict(mode="more", videos=[c]), 200)
        assert recommendations() == ["Third pick"]
