import errno
import json
import secrets
import sqlite3
import threading
import time
from contextlib import ExitStack
from copy import deepcopy

import institution
import team_ai_policy
import vimeo_transfer
from demo_source import build_server
from institution import create_app


def test_vimeo_import_insufficient_space_second_video_retry_behavior(tmp_path, monkeypatch):
    monkeypatch.delenv("CUEPORCH_PEERTUBE_ORIGIN", raising=False)
    fixture = tmp_path / "fixture"
    srv = build_server(fixture)
    with ExitStack() as stack:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        stack.callback(thread.join, 5)
        stack.callback(srv.server_close)
        stack.callback(srv.shutdown)
        loopback = f"http://127.0.0.1:{srv.server_address[1]}"

        root = tmp_path / "collection"
        (root / "objects").mkdir(parents=True)
        (root / "checkpoints").mkdir(parents=True)
        (root / "manifest.json").write_text(
            json.dumps({"schema": 1, "institution": "station", "works": []}),
            encoding="utf8",
        )

        db = tmp_path / "workspace.sqlite"
        transfer_dir = db.parent / (db.stem + "-vimeo")
        token = secrets.token_urlsafe(32)
        monkeypatch.setattr(
            institution.library_worker,
            "start",
            lambda *args, **kwargs: (lambda: None),
        )

        app = create_app(root, db, token, "station", loopback)
        for key, fn in list(app.extensions.items()):
            if key.startswith("stop_") and callable(fn):
                stack.callback(fn)

        policy = deepcopy(team_ai_policy.DEFAULTS)
        policy["features"]["caption"]["enabled"] = False
        con = sqlite3.connect(db)
        con.execute(
            "INSERT OR REPLACE INTO team_ai_policy VALUES (1,'fixture',?)",
            (json.dumps(policy),),
        )
        con.commit()
        con.close()

        client = app.test_client()
        auth = {"Authorization": f"Bearer {token}"}

        def wait(expected):
            deadline = time.time() + 20
            st = None
            while time.time() < deadline:
                st = client.get("/api/migration", headers=auth).get_json()
                if st["state"] == expected:
                    return st
                if st["state"] == "failed" and expected != "failed":
                    raise AssertionError(st)
                time.sleep(0.05)
            raise AssertionError(f"timeout waiting for {expected}: {st}")

        real_store = vimeo_transfer.store
        calls = []
        fail_72 = {"value": True}

        def store_wrapper(root_arg, source, link, expected, source_md5, **kwargs):
            clean = link.split("?")[0]
            calls.append(clean)
            if (
                fail_72["value"]
                and clean.endswith("/media/72.mp4")
                and hasattr(vimeo_transfer, "_require_capacity")
            ):
                fail_72["value"] = False

                def _err(*a, **k):
                    raise OSError(errno.ENOSPC, "fixture full")

                with monkeypatch.context() as mp:
                    mp.setattr(vimeo_transfer, "_require_capacity", _err)
                    return real_store(
                        root_arg, source, link, expected, source_md5, **kwargs
                    )
            return real_store(root_arg, source, link, expected, source_md5, **kwargs)

        monkeypatch.setattr(vimeo_transfer, "store", store_wrapper)

        r = client.post("/api/migration", json={"dry_run": True}, headers=auth)
        assert r.status_code == 202, r.data
        wait("inventoried")

        before_manifest = (root / "manifest.json").read_bytes()

        r = client.post("/api/migration", json={"dry_run": False}, headers=auth)
        assert r.status_code == 202, r.data
        failed = wait("failed")

        failed_text = json.dumps(failed).lower()
        assert "free space" in failed_text, failed_text
        assert "retry" in failed_text, failed_text

        assert (root / "manifest.json").read_bytes() == before_manifest

        checkpoint71 = transfer_dir / "checkpoints" / "71.json"
        assert checkpoint71.is_file()
        saved = json.loads(checkpoint71.read_text(encoding="utf8"))
        assert saved["files"]
        for f in saved["files"]:
            assert (transfer_dir / "objects" / f["sha256"]).is_file()

        r = client.post("/api/migration", json={"dry_run": True}, headers=auth)
        assert r.status_code == 202, r.data
        wait("inventoried")

        r = client.post("/api/migration", json={"dry_run": False}, headers=auth)
        assert r.status_code == 202, r.data
        wait("transferred")

        assert sum(1 for c in calls if c.endswith("/media/71.mp4")) == 1
        assert sum(1 for c in calls if c.endswith("/media/72.mp4")) == 2

        manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
        by_key = {
            w["source_id"].rsplit("/", 1)[-1]: w
            for w in manifest["works"]
            if "source_id" in w
        }
        w71 = next(w for k, w in by_key.items() if "71" in k)
        w72 = next(w for k, w in by_key.items() if "72" in k)
        assert w71["files"]
        assert w72["files"]
