import json
import secrets
import sqlite3
import uuid
from contextlib import ExitStack, contextmanager

import installed_editing
import library_peer_handoff
import library_privacy
from institution import create_app


@contextmanager
def _tx(path):
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    try:
        yield con
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


class _Peer:
    def __init__(self, private, log):
        self.user = {"id": "acc1"}
        self.private = private
        self.log = log

    def set_public(self, video, value):
        self.log.append(("set_public", video, value))

    def call(self, method, path):
        self.log.append(("call", method, path))
        return self

    def json(self):
        return {"privacy": {"id": 3 if self.private else 1}}


def _mode(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return value
        if parsed != value:
            return _mode(parsed)
        return value
    if isinstance(value, dict):
        if "mode" in value:
            return value["mode"]
        if "policy" in value:
            return _mode(value["policy"])
    return None


def _areas(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except Exception:
            return set()
        if parsed != value:
            return _areas(parsed)
        return set()
    if isinstance(value, dict):
        if "areas" in value:
            return set(value["areas"] or [])
        if "policy" in value:
            return _areas(value["policy"])
    return set()


def test_operator_region_policy_retires_managed_public_copy(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf-8")
    db = tmp_path / "workspace.sqlite"
    receipts = tmp_path / "receipts"
    receipts.mkdir()
    operator = secrets.token_urlsafe(32)
    monkeypatch.setattr("institution.library_worker.start", lambda *a, **k: None)
    monkeypatch.setenv("CUEPORCH_ANALYTICS_PROXIES", "127.0.0.2")
    app = create_app(root, db, operator, "station")
    master = tmp_path / "fixture.mp4"
    installed_editing.fixture(master)
    auth = {"Authorization": "Bearer " + operator}

    def tx():
        return _tx(db)

    with ExitStack() as stack:
        for name, cb in list(app.extensions.items()):
            if name.startswith("stop_"):
                stack.callback(cb)
        client = app.test_client()

        privacy = {"visibility": "public", "embed": "anywhere", "domains": [], "download": False}
        with master.open("rb") as stream:
            up = client.post(
                "/api/library/uploads", headers=auth,
                data={"file": (stream, "Managed.mp4", "video/mp4"),
                      "upload_id": uuid.uuid4().hex, "privacy": json.dumps(privacy)},
                content_type="multipart/form-data",
            )
        assert up.status_code in (200, 201, 202), up.data
        uid = up.get_json()["id"]
        pub = client.put(
            f"/api/library/work/{uid}/privacy", headers=auth,
            data=json.dumps(privacy), content_type="application/json")
        assert pub.status_code == 200, pub.data

        video, job_id = "aBcDeFgHiJk", uuid.uuid4().hex
        destination = f"https://peertube.example/videos/embed/{video}"
        with tx() as con:
            con.execute(
                "INSERT INTO publication_job(id,work,revision,want_public,scheduled,"
                "status,remote,error,kind) VALUES(?,?,?,?,?,?,?,?,?)",
                (job_id, uid, uuid.uuid4().hex, 1, 0.0, "playable", video, None, "work"))
            con.execute(
                "INSERT INTO route(kind,slug,destination,description,public_record,current_action) "
                "VALUES(?,?,?,?,?,?)",
                ("work", uid, destination, "managed public copy", 0, job_id))
        (receipts / (uid + ".json")).write_text(json.dumps({
            "work": uid, "video": video,
            "provider": "https://peertube.example", "account": "acc1"}),
            encoding="utf-8")

        rr = client.put(
            f"/api/library/work/{uid}/regions", headers=auth,
            data=json.dumps({"mode": "allow", "areas": ["US-CO"]}),
            content_type="application/json")
        assert rr.status_code == 202, rr.data

        rr_body = rr.get_json()
        assert _mode(rr_body.get("current")) == "anywhere"
        assert _mode(rr_body.get("pending")) == "allow"
        assert _areas(rr_body.get("pending")) == {"US-CO"}

        with tx() as con:
            h = library_peer_handoff.get(con, uid)
            assert h is not None
            pending = con.execute(
                "SELECT policy FROM library_regional_availability_change WHERE work=?",
                (uid,)
            ).fetchone()
            assert pending is not None
            assert json.loads(pending["policy"]) == {"mode": "allow", "areas": ["US-CO"]}
            assert con.execute(
                "SELECT policy FROM library_regional_availability WHERE work=?", (uid,)
            ).fetchone() is None

        log = []
        library_peer_handoff.process(
            tx, receipts, "https://peertube.example",
            lambda origin: _Peer(False, log), library_privacy.apply_pending)

        with tx() as con:
            assert library_privacy.region_managed(con, uid)
            assert con.execute(
                "SELECT 1 FROM library_regional_availability WHERE work=?", (uid,)
            ).fetchone() is None
            h = library_peer_handoff.get(con, uid)
            assert h["state"] == "pending" and h["attempted"] > 0
            pending = con.execute(
                "SELECT policy FROM library_regional_availability_change WHERE work=?",
                (uid,)
            ).fetchone()
            assert pending is not None
            assert json.loads(pending["policy"]) == {"mode": "allow", "areas": ["US-CO"]}
            assert con.execute(
                "SELECT policy FROM library_regional_availability WHERE work=?", (uid,)
            ).fetchone() is None

        with tx() as con:
            con.execute("UPDATE library_peer_handoff SET attempted=0 WHERE work=?", (uid,))

        library_peer_handoff.process(
            tx, receipts, "https://peertube.example",
            lambda origin: _Peer(True, log), library_privacy.apply_pending)

        with tx() as con:
            h = library_peer_handoff.get(con, uid)
            assert h["state"] == "private" and h["error"] is None
            assert con.execute(
                "SELECT 1 FROM route WHERE kind='work' AND slug=?", (uid,)
            ).fetchone() is None
            active = con.execute(
                "SELECT policy FROM library_regional_availability WHERE work=?", (uid,)
            ).fetchone()
            assert active is not None
            assert json.loads(active["policy"]) == {"mode": "allow", "areas": ["US-CO"]}
            assert con.execute(
                "SELECT 1 FROM library_regional_availability_change WHERE work=?", (uid,)
            ).fetchone() is None
            assert library_privacy.region_managed(con, uid)
        assert ("set_public", video, False) in log

        got = client.get(f"/api/library/work/{uid}/regions", headers=auth)
        assert got.status_code == 200, got.data
        cur = (got.get_json(silent=True) or {}).get("current")
        assert cur == {"mode": "allow", "areas": ["US-CO"]}

        refused = client.put(
            f"/api/routes/work/{uid}", headers=auth,
            data=json.dumps({"destination": destination,
                             "public_authorized": True, "revision": "r2"}),
            content_type="application/json")
        assert refused.status_code == 409, refused.data
