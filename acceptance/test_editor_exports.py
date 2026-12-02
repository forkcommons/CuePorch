import hashlib
import json
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from flask import Flask, send_file, render_template_string
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from browser import chromium
from test_drive_import import QuietHandler, service_worker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from institution import create_app


class EditorExports(unittest.TestCase):
    def test_private_export_intake_and_recovery(self):
        self.run_service(self.exercise)

    def test_independent_editor_file_handoffs(self):
        self.run_service(self.independent_editor_handoffs)

    def test_premiere_panel_exports_to_private_library(self):
        self.run_service(self.premiere_panel_handoff)

    def test_premiere_linked_private_library(self):
        self.run_service(self.premiere_linked_library)

    def run_service(self, exercise):
        with ExitStack() as cleanup:
            root = Path(cleanup.enter_context(TemporaryDirectory()))
            (root / "objects").mkdir()
            (root / "manifest.json").write_text(
                json.dumps(dict(institution="station", schema=1, works=[]))
            )

            export_dir = root / "exports"
            export_dir.mkdir()
            clip = root / "sample.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc=size=320x180:rate=30",
                    "-t",
                    "3",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    str(clip),
                ],
                check=True,
            )
            shutil.copyfile(clip, export_dir / "Old export.mp4")

            database = root / "workspace.sqlite"
            sqlite3.connect(database).close()
            operator = secrets.token_urlsafe(32)

            remote = Flask("cueporch-service")
            service = make_server(
                "127.0.0.1", 0, remote, request_handler=QuietHandler, threaded=True
            )
            base = f"http://127.0.0.1:{service.server_port}"

            cleanup.enter_context(
                patch.dict(
                    "os.environ",
                    {
                        "CUEPORCH_PUBLIC_URL": base,
                        "CUEPORCH_EDITOR_EXPORT_FOLDER": str(export_dir),
                    },
                )
            )
            cleanup.enter_context(patch("event_peer.host_available", return_value=True))
            cleanup.enter_context(patch("editor_exports.POLL_SECONDS", 0.15))
            cleanup.enter_context(patch("editor_exports.SETTLE_NS", 300_000_000))

            with patch("institution.library_worker.start", return_value=lambda: None):
                app = create_app(root, database, operator, "station")
            service.app = app

            def restart():
                nonlocal app
                for name, stop in list(app.extensions.items()):
                    if name.startswith("stop_"):
                        stop()
                        app.extensions.pop(name, None)
                with patch(
                    "institution.library_worker.start", return_value=lambda: None
                ):
                    app = create_app(root, database, operator, "station")
                service.app = app
                return app

            cleanup.callback(
                lambda: [
                    stop()
                    for name, stop in list(app.extensions.items())
                    if name.startswith("stop_")
                ]
            )
            cleanup.enter_context(service_worker(service))

            with sync_playwright() as playwright, chromium(playwright) as browser:
                exercise(browser, base, operator, clip, export_dir, restart)

    def compile_premiere_panel(self, clip):
        repository = Path(__file__).resolve().parents[1]
        compiled = clip.parent / "premiere-panel"
        subprocess.run([
            "node", str(repository / "ui/node_modules/typescript/bin/tsc"),
            "--strict", "--target", "ES2022", "--module", "commonjs", "--outDir", str(compiled),
            "integrations/premiere/panel.ts",
        ], cwd=repository, check=True, timeout=20)
        return compiled

    def premiere_panel_handoff(self, browser, base, operator, clip, export_dir, _restart):
        compiled = self.compile_premiere_panel(clip)
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        page.goto(base + "/operator/integrations")
        page.get_by_role("button", name="Manage editor exports").click()
        page.get_by_role("button", name="Watch for exports").click()
        expect(page.locator("#dropboxWatchStatus")).to_contain_text("Watching the configured export folder.")
        result = subprocess.run([
            "node", str(Path(__file__).with_name("premiere_export_host.cjs")),
            str(compiled), str(clip), str(export_dir),
        ], check=True, capture_output=True, text=True, timeout=15)
        name = result.stdout
        auth = {"Authorization": "Bearer " + operator}
        watch = base + "/api/integrations/editor-exports/watch"
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            jobs = page.request.get(watch, headers=auth).json()["jobs"]
            if jobs and jobs[0]["state"] == "imported":
                break
            time.sleep(.1)
        else:
            self.fail(f"Premiere export was not imported: {jobs}")
        job, = jobs
        assert job["name"] == name
        assert page.request.get(f"{base}/watch/work/{job['work']}").status == 404
        page.get_by_role("button", name="Refresh watch status").click()
        page.locator("#dropboxWatch").get_by_role("link", name=name).click()
        assert page.locator("#workspacePreview").evaluate(
            "async v => { v.muted = true; await v.play(); return v.videoWidth; }"
        ) == 320

    def premiere_linked_library(self, browser, base, operator, clip, _export_dir, _restart):
        from uuid import uuid4

        compiled = self.compile_premiere_panel(clip)
        page = browser.new_page()
        page.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        page.goto(base + "/operator/integrations")
        page.get_by_role("link", name="Link Premiere Pro to your workspace").click()
        api = page.request
        admin = {"Authorization": "Bearer " + operator}
        link_page = base + "/api/operator/premiere/link"
        endpoint = base + "/api/integrations/premiere"
        assert api.get(endpoint + "/videos").status == 401

        created = api.post(base + "/api/library/uploads", headers=admin, multipart={
            "upload_id": str(uuid4()),
            "file": {"name": "Private rehearsal.mp4", "mimeType": "video/mp4", "buffer": clip.read_bytes()},
        })
        assert created.status == 201, created.text()
        uid = created.json()["id"]
        work = base + "/api/library/work/" + uid
        versions = work + "/versions"
        before, = api.get(versions, headers=admin).json()
        expected = next(asset["sha256"] for asset in before["video_files"] if asset["role"] == "playback")

        page.get_by_role("button", name="Create link code").click()
        readonly = page.get_by_label("Link code")
        expect(readonly).to_have_value(re.compile(r"^cp_premiere_"))
        read_token = readonly.input_value()
        read_access = {"Authorization": "Bearer " + read_token}
        listed = api.get(endpoint + "/videos?q=private", headers=read_access)
        assert "no-store" in listed.headers["cache-control"]
        assert listed.json()["videos"] == [
            {"id": uid, "title": "Private rehearsal", "current": before["key"], "replace": False}]
        assert api.get(base + "/api/library", headers=read_access).status == 403
        assert api.get(base + "/watch/work/" + uid).status == 404
        replace_path = f"{endpoint}/videos/{uid}/replace"
        assert api.post(replace_path, headers=read_access).status == 403

        page.get_by_label("Allow replacing videos in this workspace").check()
        page.get_by_role("button", name="Create link code").click()
        expect(readonly).to_have_value(re.compile(r"^cp_premiere_"))
        token = readonly.input_value()
        grant = {"Authorization": "Bearer " + token}
        assert token != read_token
        assert api.get(endpoint + "/videos", headers=read_access).status == 401
        assert api.get(f"{endpoint}/videos/{uid}/media?current=old-cut", headers=grant).status == 409

        replacement = clip.parent / "Replacement.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=320x180:d=1",
                        "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(replacement)],
                       check=True, timeout=15)
        result = subprocess.run([
            "node", str(Path(__file__).with_name("premiere_link_host.cjs")), str(compiled), str(clip.parent)
        ], check=False, capture_output=True, text=True, timeout=35, input=json.dumps(dict(
            origin=base, token=token, replacement=str(replacement), expectedMedia=str(clip.parent / "objects" / expected),
        )))
        assert result.returncode == 0, result.stderr
        current, archived = api.get(versions, headers=admin).json()
        assert current["current"] and current["key"] != before["key"] and archived["key"] == before["key"]
        assert current["video_files"][0]["sha256"] == hashlib.sha256(replacement.read_bytes()).hexdigest()
        assert api.get(endpoint + "/videos", headers=grant).status == 401
        assert api.get(base + "/watch/work/" + uid).status == 404
        assert api.delete(link_page, headers=admin).status == 204

        mutation = {"X-CuePorch-Team": "1"}
        invitation = api.post(base + "/api/team/invitations", headers=admin | mutation,
                              data={"email": "premiere-admin@example.invalid", "role": "admin"})
        assert invitation.status == 201, invitation.text()
        with browser.new_context() as teammate:
            joined = teammate.request.post(base + "/api/team/join", headers=mutation, data={
                "invitation": invitation.json()["path"].split("#", 1)[1],
                "name": "Premiere admin", "password": "fixture-admin-password",
            })
            assert joined.status == 201, joined.text()
            team_link = teammate.request.post(link_page, headers=mutation | {"Authorization": "Bearer team-session"},
                                              data={"replace": True})
            assert team_link.status == 201, team_link.text()
            team_grant = {"Authorization": "Bearer " + team_link.json()["token"]}
            assert api.get(endpoint + "/videos", headers=team_grant).json()["videos"][0]["replace"]
            assert api.put(base + f"/api/team/members/{joined.json()['id']}", headers=admin | mutation,
                           data={"role": "viewer"}).status == 204
            assert api.get(endpoint + "/videos", headers=team_grant).status == 403
            assert api.post(replace_path, headers=team_grant).status == 403

    def independent_editor_handoffs(self, browser, base, operator, clip, export_dir, _restart):
        from installed_cards import select_action

        controls = browser.new_page(accept_downloads=True)
        controls.add_init_script(f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})")
        auth = {"Authorization": "Bearer " + operator}
        library = base + "/operator/library"
        api = controls.request
        folder = api.post(base + "/api/library/folders", headers=auth,
                          data={"name": "Editor returns", "parent": None, "color": "#224466"}).json()["id"]

        def upload(path, destination):
            controls.goto(library)
            controls.get_by_role("button", name="Load library").click()
            expect(controls.locator("#result")).to_have_text("Library loaded.")
            controls.get_by_role("button", name="Upload", exact=True).click()
            dialog = controls.get_by_role("dialog", name="Upload files")
            dialog.get_by_label("Upload to").select_option(destination)
            dialog.get_by_label("Choose files").set_input_files(path)
            dialog.get_by_role("button", name="Upload selected files").click()
            expect(dialog.get_by_role("status")).to_have_text("All files added.", timeout=20000)
            dialog.get_by_role("button", name="Close").click()

        upload(clip, "")
        source, = api.get(base + "/api/library", headers=auth).json()
        work = source["id"]
        endpoint = f"{base}/api/library/work/{work}"
        digest = hashlib.sha256(clip.read_bytes()).hexdigest()
        assert api.post(endpoint + "/ticket", data={"sha256": digest}).status == 403
        assert api.get(base + f"/watch/work/{work}").status == 404

        select_action(controls, "sample", "Download", work)
        dialog = controls.locator("#workDialog")
        with controls.expect_download() as received:
            dialog.get_by_role("button", name="Download original").click()
        local = received.value.path()
        assert hashlib.sha256(local.read_bytes()).hexdigest() == digest
        dialog.get_by_text("Edit in another app").click()
        guide = dialog.get_by_role("link", name="Editor import and export instructions").get_attribute("href")
        dialog.get_by_role("link", name="Download MP4 link").click()
        expect(controls.locator("#fileLinkStatus")).to_contain_text("require a retained video open to everyone")
        expect(controls.get_by_role("button", name="Prepare file links")).to_have_count(0)

        controls.goto(base + guide)
        expect(controls.locator("#editorHandoffs")).to_be_focused()
        for name in ("Kapwing", "Lightworks", "ScreenFlow", "Powtoon"):
            controls.locator("#editorHandoffs summary").get_by_text(name, exact=True).click()
        expect(controls.get_by_text("MP4 export requires a paid subscription", exact=False)).to_be_visible()
        controls.get_by_label("Find an integration").fill("Frame.io")
        controls.get_by_role("link", name="Frame.io transfer instructions").click()
        expect(controls.locator("#frameioHandoff").get_by_text("Download → Original")).to_be_visible()
        directory = api.get(base + '/api/integrations', headers=auth).json()['integrations']
        by_id = {item['id']: item for item in directory}
        assert len(by_id) == len(directory)
        expected = {'media-encoder', 'premiere', 'adobe-express', 'figma', 'canva', 'kapwing', 'powtoon',
                    'lightworks', 'screenflow', 'wordpress', 'woocommerce', 'wix', 'godaddy', 'asana', 'patreon',
                    'instagram-live', 'marketo', 'hubspot-media-bridge'}
        for key in expected:
            path = by_id[key]['manage_path']
            if path.startswith('#'):
                expect(controls.locator(path)).to_have_count(1)
            else:
                assert path.startswith('/operator/') and api.get(base + path).ok
        controls.get_by_label('Find an integration').fill('Lightworks')
        controls.get_by_role('link', name='Open Lightworks workflow').click()
        expect(controls.locator('#lightworksHandoff')).to_have_attribute('open', '')
        controls.get_by_label("Find an integration").clear()
        controls.get_by_role("button", name="Manage editor exports").click()
        controls.get_by_label("Library destination", exact=True).select_option(folder)
        controls.get_by_role("button", name="Watch for exports").click()
        expect(controls.locator("#dropboxWatchStatus")).to_contain_text("Watching the configured export folder.")
        watch_api = base + "/api/integrations/editor-exports/watch"
        assert api.get(watch_api).status == 403

        outputs = {}
        editor = Flask("file-handoff-fixture")
        for name, color in (("Kapwing", "red"), ("Lightworks", "green"), ("ScreenFlow", "blue"),
                            ("Powtoon", "purple"), ("Frame.io", "yellow")):
            output = clip.parent / f"{name} finished.mp4"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=320x180:d=1",
                 "-c:v", "libx264", "-threads", "1", "-pix_fmt", "yuv420p", str(output)],
                check=True, timeout=15,
            )
            outputs[name] = output
            editor.add_url_rule(f"/{name}.mp4", endpoint=name,
                                view_func=lambda output=output: send_file(output, as_attachment=True))
        editor.add_url_rule("/<name>", endpoint="fixture", view_func=lambda name: render_template_string(
            """<!doctype html><label>Source MP4 <input type=file></label>
               <input type=url aria-label="Public MP4 link"><button type=button>Fetch MP4</button>
               <video muted playsinline></video><p role=status></p>
               <a href="/{{ name }}.mp4">{{ 'Download original' if name == 'Frame.io' else 'Download fixture export' }}</a>
               <script>
               const video = document.querySelector('video');
               document.querySelector('[type=file]').onchange = e => {
                 video.src = URL.createObjectURL(e.target.files[0]);
               };
               document.querySelector('button').onclick = async () => {
                 const response = await fetch(document.querySelector('[type=url]').value);
                 document.querySelector('[role=status]').textContent = String(response.status);
                 if (response.ok) video.src = URL.createObjectURL(await response.blob());
               };
               </script>""", name=name))
        service = make_server("127.0.0.1", 0, editor, request_handler=QuietHandler, threaded=True)
        with service_worker(service), browser.new_context(accept_downloads=True) as independent:
            viewer = independent.new_page()
            for name, original in outputs.items():
                viewer.goto(f"http://localhost:{service.server_port}/{name}")
                if name != "Frame.io":
                    viewer.get_by_label("Source MP4").set_input_files(local)
                    assert viewer.locator("video").evaluate(
                        "async v => { await v.play(); return v.videoWidth; }"
                    ) == 320
                with viewer.expect_download() as received:
                    viewer.get_by_role("link", name="Download original" if name == "Frame.io"
                                       else "Download fixture export").click()
                target = (clip.parent / "manual" if name == "Powtoon" else export_dir) / original.name
                received.value.save_as(target)
                assert hashlib.sha256(target.read_bytes()).digest() == hashlib.sha256(original.read_bytes()).digest()

            controls.goto(f"{library}?work={work}&action=privacy")
            sharing = controls.locator("#workDialog")
            sharing.get_by_label("Link privacy").select_option("public")
            sharing.get_by_label("Embedding").select_option("anywhere")
            sharing.get_by_label("Allow viewers to download").check()
            sharing.get_by_role("button", name="Save privacy").click()
            expect(sharing.locator("#workDialogStatus")).to_contain_text("Privacy saved")
            controls.goto(f"{base}/operator/videos/{work}/file-links")
            controls.get_by_role("button", name="Prepare file links").click()
            expect(controls.locator("#fileLinkStatus")).to_have_text("Video file links ready.", timeout=30000)
            public = controls.get_by_role("link", name="Download MP4 320 × 180").get_attribute("href")
            viewer.goto(f"http://localhost:{service.server_port}/Kapwing")
            viewer.get_by_label("Public MP4 link").fill(public)
            viewer.get_by_role("button", name="Fetch MP4").click()
            expect(viewer.get_by_role("status")).to_have_text("200")
            assert viewer.locator("video").evaluate(
                "async v => { await v.play(); return v.videoWidth; }"
            ) == 320
            controls.get_by_role("button", name="Revoke file links").click()
            expect(controls.locator("#fileLinkStatus")).to_have_text("Video file links revoked.")
            assert viewer.request.get(public).status == 404

        controls.goto(base + guide)
        controls.get_by_role("button", name="Manage editor exports").click()
        expected = {outputs[name].name for name in ("Kapwing", "Lightworks", "ScreenFlow", "Frame.io")}
        deadline = time.monotonic() + 15
        jobs = []
        while time.monotonic() < deadline:
            jobs = api.get(watch_api, headers=auth).json()["jobs"]
            if {job["name"] for job in jobs if job["state"] == "imported"} == expected:
                break
            time.sleep(0.1)
        else:
            self.fail(f"Expected the finished exports, received {jobs!r}")
        controls.get_by_role("button", name="Refresh watch status").click()
        for name in expected:
            expect(controls.locator("#dropboxWatch").get_by_role("link", name=name)).to_be_visible()
        controls.get_by_role("button", name="Stop watching").click()
        expect(controls.locator("#dropboxWatchStatus")).to_have_text("Folder watching is off.")
        upload(clip.parent / "manual" / outputs["Powtoon"].name, folder)
        items = {row["title"]: row for row in api.get(base + "/api/library", headers=auth).json()}
        manifest = json.loads((clip.parent / "manifest.json").read_text())["works"]
        records = {row["id"]: row for row in manifest}
        for name, original in outputs.items():
            title = original.stem
            saved = items[title]
            assert saved["folder"] == folder
            assert api.get(base + f"/watch/work/{saved['id']}").status == 404
            assert records[saved["id"]]["source_upload_sha256"] == hashlib.sha256(original.read_bytes()).hexdigest()
            controls.goto(f"{base}/operator/videos/{saved['id']}")
            preview = controls.locator("#workspacePreview")
            expect(preview).to_be_visible()
            assert preview.evaluate(
                "async v => {v.muted=true; await v.play(); return v.videoWidth;}"
            ) == 320
        print("Five independent editor handoffs preserved exact exports, private folder placement, and 320px playback.")

    def exercise(self, browser, base, operator, clip, export_dir, restart):
        page = browser.new_page()
        page.add_init_script(
            f"sessionStorage.setItem('cueporchOperator', {json.dumps(operator)})"
        )
        api = page.context.request
        token = operator
        auth = {"Authorization": f"Bearer {token}"}
        watch_url = base + "/api/integrations/editor-exports/watch"

        anon = api.get(watch_url)
        assert anon.status == 403, anon.text()

        folder_resp = api.post(
            base + "/api/library/folders",
            headers=auth,
            data={"name": "Edits", "parent": None, "color": "#224466"},
        )
        assert folder_resp.status == 201, folder_resp.text()
        folder_id = folder_resp.json()["id"]

        page.goto(base + "/operator/integrations")
        page.get_by_text("Manage editor exports", exact=True).click()
        page.get_by_label("Library destination", exact=True).select_option(
            value=folder_id
        )
        page.get_by_role("button", name="Watch for exports").click()
        expect(page.locator("#dropboxWatchStatus")).to_contain_text(
            "Watching the configured export folder."
        )

        initial = api.get(watch_url, headers=auth).json()
        assert initial["jobs"] == []
        assert initial["destination"] == folder_id

        out_dir = Path(export_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        part_path = out_dir / "New cut.part"
        final_path = out_dir / "New cut.mp4"
        assert not final_path.exists(), "refusing to overwrite existing export"
        shutil.copyfile(clip, part_path)
        part_path.rename(final_path)

        def wait_for_jobs(count):
            deadline = time.monotonic() + 12
            last = None
            while time.monotonic() < deadline:
                resp = api.get(watch_url, headers=auth)
                assert resp.status == 200, resp.text()
                last = resp.json()
                jobs = last.get("jobs", [])
                if len(jobs) == count and all(
                    job.get("state") == "imported" for job in jobs
                ):
                    return jobs
                time.sleep(0.1)
            raise AssertionError(
                f"Timed out waiting for {count} imported editor export jobs; "
                f"last={last!r}"
            )

        first = wait_for_jobs(1)[0]
        assert first["name"] == "New cut.mp4"
        assert first["work"]
        assert final_path.read_bytes() == clip.read_bytes()

        work = first["work"]
        from contextlib import closing

        with closing(sqlite3.connect(clip.parent / "workspace.sqlite")) as db:
            assert (
                db.execute(
                    "SELECT folder FROM library_placement WHERE work=?", (work,)
                ).fetchone()[0]
                == folder_id
            )
        works = json.loads((clip.parent / "manifest.json").read_text(encoding="utf8"))[
            "works"
        ]
        row = next(row for row in works if row["id"] == work)
        assert (
            row["source_upload_sha256"] == hashlib.sha256(clip.read_bytes()).hexdigest()
        )

        assert api.get(base + "/watch/work/" + work).status == 404
        page.get_by_role("button", name="Refresh watch status").click()
        page.locator("#dropboxWatch").get_by_role("link", name="New cut.mp4").click()
        video = page.locator("#workspacePreview")
        video.wait_for(state="visible")
        assert (
            video.evaluate(
                "async v => {v.muted=true; await v.play(); return v.videoWidth}"
            )
            == 320
        )

        restart()
        shutil.copyfile(clip, export_dir / "Second cut.mp4")
        jobs = wait_for_jobs(2)
        jobs_by_name = {job["name"]: job["work"] for job in jobs}
        assert set(jobs_by_name) == {"New cut.mp4", "Second cut.mp4"}
        assert jobs_by_name["New cut.mp4"] == first["work"]
        assert (export_dir / "Old export.mp4").read_bytes() == clip.read_bytes()
        self.design_editor_handoffs(browser, base, auth, clip, export_dir, work)
        imported = wait_for_jobs(4)
        for name in ("Figma animation.mp4", "Canva animation.mp4"):
            result = next(job for job in imported if job["name"] == name)
            assert api.get(base + "/watch/work/" + result["work"]).status == 404
            assert (export_dir / name).read_bytes() == clip.read_bytes()
        page.goto(base + "/operator/integrations")
        page.get_by_role("button", name="Manage editor exports").click()
        page.get_by_text("Canva and Figma video files").click()
        expect(page.get_by_text("In Canva, choose Share", exact=False)).to_be_visible()
        for name in ("Figma animation.mp4", "Canva animation.mp4"):
            page.locator("#dropboxWatch").get_by_role("link", name=name).click()
            assert page.locator("#workspacePreview").evaluate(
                "async v => {v.muted=true; await v.play(); return v.videoWidth}"
            ) == 320
            page.goto(base + "/operator/integrations")
            page.get_by_text("Manage editor exports", exact=True).click()
        page.get_by_role("button", name="Stop watching").click()
        expect(page.locator("#dropboxWatchStatus")).to_have_text(
            "Folder watching is off."
        )
        shutil.copyfile(clip, export_dir / "After stop.mp4")
        time.sleep(0.65)
        assert api.get(watch_url, headers=auth).json() == {"enabled": False, "jobs": []}
        assert (
            len(json.loads((clip.parent / "manifest.json").read_text())["works"]) == 4
        )
        print(
            "Editor output intake preserved source and exact bytes, played privately, resumed without duplicate imports, and stopped on request."
        )

    def design_editor_handoffs(self, browser, base, auth, clip, export_dir, work):
        repo = Path(__file__).resolve().parents[1]
        compiler = ["node", str(repo / "ui/node_modules/typescript/bin/tsc"), "--strict", "--target", "ES2022"]
        compiled = clip.parent / "design-editors"
        subprocess.run(
            [*compiler, "--module", "none", "--outFile", str(compiled / "figma.js"), "integrations/figma/main.ts"],
            cwd=repo, check=True, capture_output=True,
        )
        subprocess.run(
            [*compiler, "--module", "ES2022", "--outDir", str(compiled), "integrations/canva/workflow.ts"],
            cwd=repo, check=True, capture_output=True,
        )
        editor = Flask("design-editor-host")
        for route, path in {
            "/": repo / "acceptance/design_editor_host.html",
            "/figma-ui": repo / "integrations/figma/ui.html",
            "/figma.js": compiled / "figma.js",
            "/canva.js": compiled / "workflow.js",
            "/animation.mp4": clip,
        }.items():
            editor.add_url_rule(route, endpoint=route, view_func=lambda path=path: send_file(path))
        server = make_server("127.0.0.1", 0, editor, request_handler=QuietHandler, threaded=True)
        with service_worker(server), browser.new_context(accept_downloads=True) as context:
            host = context.new_page()
            host.goto(f"http://127.0.0.1:{server.server_port}/")
            api = context.request
            retained = clip.read_bytes()
            digest = hashlib.sha256(retained).hexdigest()
            prefix = f"{base}/api/library/work/{work}"
            assert api.post(prefix + "/ticket", data={"sha256": digest}).status == 403
            granted = api.post(prefix + "/ticket", headers=auth, data={"sha256": digest})
            assert granted.ok, granted.text()
            download = api.get(base + granted.json()["download"])
            assert download.ok and download.body() == retained
            local = compiled / "Library original.mp4"
            local.write_bytes(download.body())

            figma = host.frame_locator("iframe")
            figma.get_by_role("button", name="Export selected frame as MP4").click()
            expect(figma.get_by_role("status")).to_contain_text("Select one animated frame")
            figma.get_by_label("Video from CuePorch").set_input_files(local)
            figma.get_by_role("button", name="Place video in Figma").click()
            expect(figma.get_by_role("status")).to_have_text("Video added to the canvas.")
            assert host.evaluate("shape.fills") == [{"type": "VIDEO", "scaleMode": "FIT", "videoHash": "simulated-video-fill"}]
            assert host.evaluate("calls[0].import") == digest
            host.evaluate("selectAnimation()")
            figma.get_by_role("button", name="Export selected frame as MP4").click()
            with host.expect_download() as figma_export:
                figma.get_by_role("link", name="Download MP4").click()
            figma_export.value.save_as(export_dir / figma_export.value.suggested_filename)
            assert host.evaluate("calls[1].figmaExport") == {"format": "MP4", "fps": 30, "quality": "HIGH"}

            file_api = prefix + "/file-links"
            assert api.get(file_api, headers=auth).json()["state"] == "unavailable"
            settings = {"visibility": "public", "embed": "anywhere", "download": True, "domains": []}
            assert api.put(prefix + "/privacy", headers=auth, data=settings).status == 200
            version = api.get(file_api, headers=auth).json()["version"]
            assert api.post(file_api, headers=auth, data={"version": version}).status == 202
            until = time.monotonic() + 25
            while time.monotonic() < until:
                links = api.get(file_api, headers=auth).json()
                if links["state"] in {"ready", "failed"}:
                    break
                time.sleep(0.1)
            assert links["state"] == "ready", links
            file = links["files"][0]
            context.route("https://library.example/file-links/**", lambda route: route.fulfill(
                response=api.get(base + route.request.url.removeprefix("https://library.example"))
            ))
            url = host.get_by_label("Download MP4 URL")
            url.fill("https://library.example" + file["play"])
            host.get_by_role("button", name="Add CuePorch video").click()
            expect(host.get_by_role("status")).to_contain_text("Copy the Download MP4")
            url.fill("https://library.example" + file["download"])
            host.get_by_role("button", name="Add CuePorch video").click()
            expect(host.get_by_role("status")).to_have_text("Canva video added")
            assert host.evaluate("calls[2].upload.url") == "https://library.example" + file["download"]
            assert host.evaluate("calls[3].asset.ref") == "simulated-asset"
            assert api.delete(file_api, headers=auth, data={"id": links["id"]}).status == 204
            host.get_by_role("button", name="Add CuePorch video").click()
            expect(host.get_by_role("status")).to_have_text("Canva could not fetch this video.")
            assert api.put(prefix + "/privacy", headers=auth, data=settings | {"visibility": "private", "embed": "disabled"}).status == 200

            host.evaluate("window.cancelCanvaExport = true")
            host.get_by_role("button", name="Prepare Canva export").click()
            expect(host.get_by_role("status")).to_have_text("Canva export canceled")
            expect(host.get_by_role("button", name="Open Canva MP4")).to_have_count(0)
            host.evaluate("window.cancelCanvaExport = false")
            host.get_by_role("button", name="Prepare Canva export").click()
            expect(host.get_by_role("status")).to_have_text("Canva MP4 ready")
            assert host.evaluate("calls.at(-1).canvaExport") == {"acceptedFileTypes": [{"type": "video", "zipped": "never"}]}
            context.route("https://canva-export.example/animation.mp4", lambda route: route.fulfill(
                body=retained, content_type="video/mp4",
                headers={"Content-Disposition": 'attachment; filename="Canva animation.mp4"'},
            ))
            with host.expect_download() as canva_export:
                host.get_by_role("button", name="Open Canva MP4").click()
            canva_export.value.save_as(export_dir / canva_export.value.suggested_filename)


if __name__ == "__main__":
    unittest.main()
