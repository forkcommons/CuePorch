"""Owner-managed archive of retired seller exports, separate from works and grants."""
from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3

from institution import create_app


def test_private_seller_exports(tmp_path):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(dict(institution="station", schema=1, works=[])))
    key = "fixture-owner-credential-of-sufficient-length"
    db = tmp_path / "station.db"
    app = create_app(tmp_path, db, key, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        c = app.test_client()
        path = "/api/migration/seller-exports"
        owner = {"Authorization": "Bearer " + key}
        csv = b"\xef\xbb\xbfreference,amount\r\n2026-01,10\r\n"
        def upload(data, headers=owner):
            return c.post(path, headers=headers, data={"kind": "sales", "label": "Archive sales January",
                          "file": (BytesIO(data), "sales.csv")})
        assert upload(csv, {}).status_code == 403 and c.get(path).status_code == 403
        assert upload(csv, owner | {"Origin": "https://elsewhere.example"}).status_code == 403
        assert upload(b"a,b\n1,2,3").status_code == 422
        saved = upload(csv)
        digest = sha256(csv).hexdigest()
        assert saved.status_code == 201 and saved.json == dict(digest=digest, rows=1)
        assert upload(csv).status_code == 200
        reports = c.get(path, headers=owner).json["exports"]
        assert reports == [dict(kind="sales", digest=digest, label="Archive sales January", rows=1, bytes=len(csv))]
        assert c.get(path + "/closure.json").status_code == 403
        c.post(path, headers=owner, data={"kind": "sales", "label": "Archive sales January", "storefront": "Arts shop",
                                         "purchase_reference": "January statement", "file": (BytesIO(csv), "sales.csv")})
        closure = c.get(path + "/closure.json", headers=owner)
        assert closure.cache_control.no_store and closure.json["retained_seller_reports"][0]["digest"] == digest
        assert closure.json["retained_seller_reports"][0]["references"] == [
            {"storefront":"Arts shop", "purchase_reference":"January statement"}]
        assert {row["category"] for row in closure.json["transfer_exceptions"] if row["status"] == "not_transferred"} == {
            "purchases", "rentals", "subscriptions", "payouts", "refunds", "watch_history"}
        url = f"{path}/sales/{digest}"
        assert c.get(url).status_code == 403
        received = c.get(url, headers=owner)
        assert received.data == csv and received.cache_control.no_store
        assert received.headers["Content-Disposition"].startswith("attachment;")
        assert json.loads(manifest.read_text())["works"] == []
        with sqlite3.connect(db) as con:
            assert con.execute("SELECT count(*) FROM grant_access").fetchone()[0] == 0
        from browser import chromium
        from playwright.sync_api import sync_playwright, expect
        from werkzeug.serving import make_server
        from test_drive_import import service_worker
        server = make_server("127.0.0.1", 0, app, threaded=True)
        with service_worker(server), sync_playwright() as pw, chromium(pw) as browser:
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_port}/operator/migration")
            page.get_by_label("Operator credential").fill(key)
            page.get_by_text("Vimeo On Demand seller records", exact=True).click()
            page.get_by_label("Report type").select_option("fans")
            page.get_by_label("Storefront or report reference").fill("Prior opt-in list")
            page.get_by_label("Exported CSV").set_input_files({"name": "fans.csv", "mimeType": "text/csv", "buffer": csv})
            page.get_by_role("button", name="Save private copy").click()
            expect(page.locator("#sellerStatus")).to_have_text("Private report saved.")
            item = page.get_by_role("listitem").filter(has_text="Prior opt-in list")
            with page.expect_download() as transfer:
                item.get_by_role("button", name="Download CSV").click()
            assert Path(transfer.value.path()).read_bytes() == csv
