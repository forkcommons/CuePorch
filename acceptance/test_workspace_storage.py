import secrets
import hashlib
import re
from contextlib import ExitStack

from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright, expect

import institution
from institution import create_app
from cueporch import dump, work_id
from test_drive_import import QuietHandler, service_worker
from browser import chromium


def test_operator_storage_browser(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    objects = root / "objects"
    objects.mkdir(parents=True)
    (root / "manifest.json").write_text(
        '{"institution":"station","schema":1,"works":[]}',
        encoding="utf-8",
    )
    db = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)

    monkeypatch.setattr(institution.library_worker, "start", lambda *args, **kwargs: None)
    app = create_app(root, db, operator, "station")

    with ExitStack() as stack:
        for name, callback in list(app.extensions.items()):
            if name.startswith("stop_"):
                stack.callback(callback)

        server = make_server(
            "127.0.0.1",
            0,
            app,
            threaded=True,
            request_handler=QuietHandler,
        )

        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            base_url = f"http://127.0.0.1:{server.server_port}"
            page = browser.new_page()

            unauth = page.request.get(f"{base_url}/api/library/storage")
            assert unauth.status == 403

            page.goto(f"{base_url}/operator")
            page.get_by_label("Operator credential").fill(operator)
            page.get_by_role("button", name="Open workspace overview").click()
            page.get_by_role("button", name="Check storage").click()

            expect(
                page.get_by_text(re.compile(r"Archive:\s*empty \(0 B\)\."))
            ).to_be_visible()
            expect(page.locator("body")).to_contain_text(
                re.compile(r"Host disk free: \d+")
            )

            first = b"abc"
            second = b"defg"
            (objects / hashlib.sha256(first).hexdigest()).write_bytes(first)
            (objects / hashlib.sha256(second).hexdigest()).write_bytes(second)
            (objects / "junk-name").write_bytes(b"junk")
            (objects / hashlib.sha256(b"nested").hexdigest()).mkdir()

            page.get_by_role("button", name="Check storage").click()
            expect(page.locator("body")).to_contain_text("2 objects")
            expect(page.locator("body")).to_contain_text("7 B")

            auth = page.request.get(
                f"{base_url}/api/library/storage",
                headers={"Authorization": "Bearer " + operator},
            )
            assert auth.status == 200
            assert "no-store" in auth.headers.get("cache-control", "")

            data = auth.json()
            assert data["archive_objects"] == 2
            assert data["archive_object_bytes"] == 7
            assert data["managed_storage_bytes"] == 7
            assert data["managed_storage_exempt_bytes"] == 0
            assert data["host_volume_free_bytes"] > 0

            def work(name, media):
                return dict(id=work_id("station", "cueporch-upload", name), title=name,
                            provider="cueporch-upload", source_id=name, source_url="",
                            files=[dict(role="playback", format="mp4",
                                        sha256=hashlib.sha256(media).hexdigest(), bytes=len(media))])

            public = work("Public fixture", first)
            private = work("Independent private fixture", first)
            manifest = dict(institution="station", schema=1, works=[public])
            dump(root / "manifest.json", manifest)
            headers = {"Authorization": "Bearer " + operator}
            privacy_url = f"{base_url}/api/library/work/{public['id']}/privacy"
            for embed, counted, exempt in (("disabled", 4, 3), ("anywhere", 7, 0), ("disabled", 4, 3)):
                updated = page.request.put(privacy_url, headers=headers, data=dict(visibility="public", embed=embed))
                assert updated.ok, updated.text()
                page.get_by_role("button", name="Check storage").click()
                expect(page.locator("#homeManagedStorage")).to_have_text(
                    f"Managed storage: {counted} B · {exempt} B exempt.")
                result = page.request.get(f"{base_url}/api/library/storage", headers=headers).json()
                assert result["archive_object_bytes"] == 7
                assert result["managed_storage_bytes"] == counted
            manifest["works"].append(private)
            dump(root / "manifest.json", manifest)
            page.get_by_role("button", name="Check storage").click()
            expect(page.locator("#homeManagedStorage")).to_have_text("Managed storage: 7 B · 0 B exempt.")

            page.get_by_label("Operator credential").fill(operator + "-changed")
            expect(page.locator("#workspaceHomeData")).to_be_hidden()
