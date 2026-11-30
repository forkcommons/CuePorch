"""Recovery exercises using real archives, SQLite, and isolated browser playback."""

from contextlib import ExitStack, closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import secrets
import sqlite3
from time import monotonic, sleep
from types import SimpleNamespace

from PIL import Image
from playwright.sync_api import expect, sync_playwright
import pytest
from werkzeug.serving import make_server

from browser import chromium
from cueporch import checksum
from deploy import recovery
import export_institution
from export_institution import export
from institution import create_app
from protected_dash_media import package
from test_drive_import import QuietHandler, service_worker
from test_protected_dash_media import build_fixture


TEAM = {"X-CuePorch-Team": "1"}
PASSWORD = "Synthetic private viewing password"


@pytest.fixture
def peer_boundary(monkeypatch):
    host_calls = []

    def compose(host, *args, **options):
        host_calls.append((host, args))
        if "ps" in args:
            return SimpleNamespace(stdout="postgres\npeertube\n")
        if stream := options.get("stdout"):
            stream.write(b"simulated peer volume")
        if stream := options.get("stdin"):
            assert stream.read() == b"simulated peer volume"

    monkeypatch.setattr(recovery, "compose", compose)
    monkeypatch.setattr(recovery, "subprocess", SimpleNamespace(
        check_output=lambda *args, **options: "",
        run=lambda *args, **options: SimpleNamespace(returncode=0),
    ))
    return host_calls


def collection_at(path):
    root = path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    return root


def host_at(path):
    host = path / "host"
    host.mkdir()
    (host / ".env").write_text("HTTP_PORT=8000\nRTMP_PORT=1935\n", encoding="utf-8")
    (host / "compose.yml").write_text("services: {}\n", encoding="utf-8")
    return host


def test_portable_export_rejects_destinations_inside_collection_without_writes(tmp_path, monkeypatch):
    collection = collection_at(tmp_path)
    database = tmp_path / "institution.sqlite"
    before = set(collection.rglob("*"))

    def reject_staging(*args, **kwargs):
        pytest.fail("Export tried to create a staging directory inside the collection")

    monkeypatch.setattr(export_institution.tempfile, "TemporaryDirectory", reject_staging)
    direct = collection / "portable"
    deep = collection / "objects" / ".." / "new" / "nested" / "portable"
    for target in (direct, deep):
        with pytest.raises(ValueError, match="outside the source collection"):
            export(collection, database, target)
        assert set(collection.rglob("*")) == before
    assert not database.exists()


def test_private_seller_reports_survive_snapshot_but_stay_out_of_portable_export(tmp_path, peer_boundary, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    source = tmp_path / "source"
    source.mkdir()
    host, collection = host_at(source), collection_at(source)
    database = collection / "institution.sqlite"
    key = secrets.token_urlsafe(32)
    (database.parent / "operator.json").write_text(json.dumps({"operator": key}), encoding="utf-8")
    auth = {"Authorization": "Bearer " + key}
    team = TEAM | {"Authorization": "Bearer team-session"}
    password = "Synthetic restore password"
    path = "/api/migration/seller-exports"
    records = [
        ("sales", "Confidential seller ledger", b"order,email,amount\r\n123,buyer@example.test,27.00\r\n"),
        ("fans", "Confidential consent list", b"\xef\xbb\xbfemail,opt_in\r\nfan@example.test,yes\r\n"),
        ("analytics", "Confidential analytic report", b"video,views\r\nSeller archive,108\r\n"),
    ]
    expected = [
        dict(kind=kind, label=label, digest=sha256(content).hexdigest(), rows=1, bytes=len(content))
        for kind, label, content in records
    ]

    def app_at(cleanup, library, db):
        app = create_app(library, db, key, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        return app

    with ExitStack() as cleanup:
        app = app_at(cleanup, collection, database)
        operator = app.test_client()
        account_ids = []
        for name in ("owner", "admin"):
            invite = operator.post("/api/team/invitations", headers=TEAM | auth,
                                   json={"email": f"{name}@example.test", "role": "admin"})
            assert invite.status_code == 201, invite.text
            joined = app.test_client().post("/api/team/join", headers=TEAM, json={
                "invitation": invite.json["path"].split("#", 1)[1], "name": name, "password": password,
            })
            assert joined.status_code == 201, joined.text
            account_ids.append(joined.json["id"])
        promoted = operator.put(f"/api/team/owner/{account_ids[0]}", headers=TEAM | auth, json={"previous": None})
        assert promoted.status_code == 204, promoted.text
        for stored, (kind, label, content) in zip(expected, records):
            uploaded = operator.post(path, headers=auth, data={
                "kind": kind, "label": label, "file": (BytesIO(content), f"{kind}.csv"),
            })
            assert uploaded.status_code == 201, uploaded.text
            assert uploaded.json == {"digest": stored["digest"], "rows": 1}

    portable, snapshot = tmp_path / "portable", tmp_path / "snapshot"
    with closing(sqlite3.connect(database)) as connection:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        connection.execute("UPDATE vimeo_seller_export SET label=label")
        connection.commit()
        assert database.with_name("institution.sqlite-wal").is_file()
        export(collection, database, portable)
        recovery.backup(host, collection, database, snapshot)

    files = [file for file in portable.rglob("*") if file.is_file()]
    assert files
    assert not any(file.name.startswith("institution.sqlite") or file.name == "operator.json" for file in files)
    for file in files:
        data = file.read_bytes()
        assert b"vimeo_seller_export" not in data and key.encode() not in data
        for record, (_, label, content) in zip(expected, records):
            assert label.encode() not in data and content not in data and record["digest"].encode() not in data

    restored = tmp_path / "restored"
    recovery.restore(snapshot, restored, 29000, 21935)
    assert json.loads((restored / "operator.json").read_text(encoding="utf-8"))["operator"] == key
    restored_database = restored / "institution.sqlite"
    with ExitStack() as cleanup:
        app = app_at(cleanup, restored / "collection", restored_database)
        owner, admin = app.test_client(), app.test_client()
        for client, role in ((owner, "owner"), (admin, "admin")):
            login = client.post("/api/team/session", headers=TEAM,
                                json={"email": f"{role}@example.test", "password": password})
            assert login.status_code == 200 and login.json["role"] == role, login.text
        assert admin.get(path, headers=team).status_code == 403
        assert app.test_client().get(path).status_code == 403
        listing = owner.get(path, headers=team)
        assert listing.status_code == 200 and listing.cache_control.no_store
        assert {item["digest"]: item for item in listing.json["exports"]} == {
            item["digest"]: item for item in expected
        }
        for record, (_, _, content) in zip(expected, records):
            download = f"{path}/{record['kind']}/{record['digest']}"
            assert admin.get(download, headers=team).status_code == 403
            assert app.test_client().get(download).status_code == 403
            detached = owner.get(download, headers=team)
            assert detached.status_code == 200 and detached.data == content and detached.cache_control.no_store
            assert detached.headers["Content-Disposition"].startswith("attachment;")
        assert owner.get("/api/library", headers=team).json == []
        with closing(sqlite3.connect(restored_database)) as connection:
            for table in ("grant_access", "viewer_registrant", "library_mailchimp_form_delivery",
                          "library_constant_contact_form_delivery"):
                assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def residue(root):
    scratch = root / "protected-dash" / ".protected-clear-abcde123"
    scratch.mkdir()
    (scratch / "dash.mpd").write_bytes(b"synthetic sensitive scratch")
    unreferenced = root / "protected-dash" / ("b" * 32)
    unreferenced.mkdir()
    (unreferenced / "dash.mpd").write_bytes(b"inactive derivative")
    return scratch


@pytest.mark.parametrize("with_older_cut", [False, True], ids=["legacy", "retained-review-cut"])
def test_host_snapshot_copies_only_active_complete_generations(tmp_path, peer_boundary, with_older_cut):
    host, collection = host_at(tmp_path), collection_at(tmp_path)
    original = tmp_path / "original.mp4"
    build_fixture(original)
    current, older = "a" * 32, "c" * 32
    generations = {current, older} if with_older_cut else {current}
    protected = collection / "protected-dash"
    for generation in generations:
        package(original, protected / generation)
    scratch = residue(collection)
    database = tmp_path / "institution.sqlite"
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("CREATE TABLE library_protected_media (generation TEXT)")
        con.execute("INSERT INTO library_protected_media VALUES (?)", (current,))
        if with_older_cut:
            con.execute("""CREATE TABLE library_protected_cut (
                work TEXT NOT NULL, cut TEXT NOT NULL, source TEXT NOT NULL, parent_generation TEXT NOT NULL,
                state TEXT NOT NULL, generation TEXT, kid BLOB, sealed BLOB, PRIMARY KEY(work,cut))""")
            con.executemany("INSERT INTO library_protected_cut VALUES (?,?,?,?,?,?,NULL,NULL)", [
                ("fixture", "retained", "source", current, "ready", older),
                ("fixture", "queued", "other-source", current, "queued", None),
            ])
    target = tmp_path / "snapshot"
    recovery.backup(host, collection, database, target)
    hashes = json.loads((target / "snapshot.json").read_text(encoding="utf-8"))
    first = tmp_path / "restored"
    recovery.restore(target, first, 29000, 21935)
    for copy in (target, first):
        archived = copy / "collection" / "protected-dash"
        assert {path.name for path in archived.iterdir()} == generations
        for generation in generations:
            files = {path.name: checksum(path) for path in (protected / generation).iterdir()}
            assert files == {path.name: checksum(path) for path in (archived / generation).iterdir()}
            assert all(hashes[f"collection/protected-dash/{generation}/{name}"] == digest
                       for name, digest in files.items())
    assert scratch.is_dir()
    assert (host, ("start", "peertube")) in peer_boundary

    damaged = protected / (older if with_older_cut else current)
    next(damaged.glob("chunk-*.m4s")).unlink()
    bad = tmp_path / "incomplete"
    with pytest.raises(ValueError, match="Incomplete protected generation"):
        recovery.backup(host, collection, database, bad)
    assert not bad.exists()
    assert (target / "snapshot.json").is_file()


def auth_for(secret):
    return TEAM | {"Authorization": "Bearer " + secret}


def serve(stack, home, key):
    app = create_app(home / "collection", home / "institution.sqlite", key, "station")
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)
    server = make_server("127.0.0.1", 0, app, threaded=True, request_handler=QuietHandler)
    stack.enter_context(service_worker(server))
    return app.test_client(), f"http://127.0.0.1:{server.server_port}"


def wait_ready(client, control, auth):
    deadline = monotonic() + 45
    while monotonic() < deadline:
        status = client.get(control, headers=auth).get_json()
        if status.get("state") == "ready":
            return
        if status.get("state") == "failed":
            raise AssertionError(status)
        sleep(.1)
    raise AssertionError(status)


def view(browser, base, watch, denial=False):
    with browser.new_context() as viewer:
        page = viewer.new_page()
        url = base + watch
        assert page.goto(url).status == 200
        page.locator('input[type="password"]').fill(PASSWORD)
        with page.expect_response(lambda response: response.url.endswith("/license")) as attempt:
            page.get_by_role("button", name="Watch video").click()
            expect(page.locator("#protectedPlayback")).to_be_attached()
            config = json.loads(page.locator("#protectedPlayback").text_content())
            page.locator("video").evaluate("""video => {
                window.frameCount = 0;
                function frame() { window.frameCount++; video.requestVideoFrameCallback(frame); }
                video.requestVideoFrameCallback(frame);
                video.muted = true; video.play().catch(() => {});
            }""")
        if denial:
            assert attempt.value.status == 404
            assert page.evaluate("window.frameCount") == 0
        else:
            assert attempt.value.status == 200
            page.wait_for_function("window.frameCount >= 4", timeout=15000)
            with Image.open(BytesIO(page.locator("video").screenshot())) as frame:
                red, green, blue = frame.convert("RGB").getpixel((frame.width // 2, frame.height // 2))
            assert red > 170 and green < 65 and 30 <= blue <= 95
        return config["license"]


def attach_brand(client, auth):
    logo = BytesIO()
    Image.new("RGB", (32, 32), "#662893").save(logo, "PNG")
    artwork = logo.getvalue()
    uploaded = client.post("/api/review-logos", headers=auth,
                           data={"logo": (BytesIO(artwork), "mark.png")})
    assert uploaded.status_code == 201
    settings = {"name": "Archive", "style": {"logo": uploaded.json["logo"], "font": "mono"}}
    fixture = Path(__file__).with_name("fixtures") / "brand-font-block.ttf"
    content = fixture.read_bytes() if fixture.is_file() else None
    request = ({"data": {"settings": json.dumps(settings), "font": (BytesIO(content), fixture.name)}}
               if content else {"json": settings})
    saved = client.post("/api/library/brand-kits", headers=auth, **request)
    assert saved.status_code == 201, saved.text
    if content:
        assert saved.json["style"]["custom_font"] == sha256(content).hexdigest()
    return saved.json, artwork, content


def test_protected_restore_preserves_privacy_brand_and_owner_recovery(tmp_path, monkeypatch, peer_boundary):
    pytest.importorskip("library_protected_media", reason="requires protected playback routes")
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    original_key, destination_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    source_auth, destination_auth = auth_for(original_key), auth_for(destination_key)
    source = tmp_path / "source"
    source.mkdir()
    host, collection = host_at(source), collection_at(source)
    (source / "operator.json").write_text(json.dumps({"operator": original_key}), encoding="utf-8")
    original = tmp_path / "original.mp4"
    build_fixture(original)

    with ExitStack() as stack:
        client, _base = serve(stack, source, original_key)
        privacy = {"visibility": "password", "embed": "disabled", "domains": [], "download": False}
        with original.open("rb") as video:
            uploaded = client.post("/api/library/uploads", headers=source_auth, data={
                "file": (video, "Protected fixture.mp4", "video/mp4"), "upload_id": secrets.token_hex(16),
                "privacy": json.dumps(privacy | {"password": PASSWORD}),
            })
        assert uploaded.status_code in (200, 201, 202), uploaded.text
        work = uploaded.json["id"]
        watch, api = "/watch/work/" + work, "/api/library/work/" + work
        control = api + "/protected-playback"
        before = client.post(watch, data={"password": PASSWORD})
        assert before.status_code == 200, before.text
        clear_page = before.text
        clear_path = re.search(r'src="(/shared-video/[^"#]+)', clear_page)[1]
        assert client.get(clear_path).status_code == 200
        started = client.put(control, headers=source_auth, json={"action": "enable"})
        assert started.status_code == 200, started.text
        wait_ready(client, control, source_auth)
        kit, logo, font = attach_brand(client, source_auth)
    residue(collection)
    snapshot, portable = tmp_path / "snapshot", tmp_path / "portable"
    database = source / "institution.sqlite"
    recovery.backup(host, collection, database, snapshot)
    export(collection, database, portable)
    rights = json.loads((portable / "rights-and-routes.json").read_text(encoding="utf-8"))
    record, = rights["library_protected_media"]
    assert record["work"] == work and record["privacy"] == privacy and record["state"] == "ready"
    assert not {"sealed", "kid", "generation", "password_hash", "share_key"} & record.keys()
    assert original_key not in json.dumps(rights)
    assert not (portable / "collection" / "protected-dash").exists()
    archived_kit, = rights["team_brand_kit_revision"]
    style = archived_kit["settings"]["style"]
    assert (portable / style["artwork"]["path"]).read_bytes() == logo
    if font:
        assert (portable / style["font_asset"]["path"]).read_bytes() == font
    manifest = json.loads((portable / "collection" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["works"][0]["publication"] == "private"
    files = manifest["works"][0]["files"]
    archived = portable / "collection" / "objects"
    original_digest = next(item["sha256"] for item in files if item["role"] == "original")
    assert (archived / original_digest).read_bytes() == original.read_bytes()
    assert any(item["sha256"] == record["retained"] and item["role"] == "playback" for item in files)
    assert checksum(archived / record["retained"]) == record["retained"]

    recovered, rotated = tmp_path / "recovered", tmp_path / "rotated"
    recovery.restore(snapshot, recovered, 29000, 21935)
    recovery.restore(snapshot, rotated, 39000, 31935)
    (rotated / "operator.json").write_text(json.dumps({"operator": destination_key}), encoding="utf-8")
    snapshot_hash = checksum(snapshot / "snapshot.json")
    archived_key_hash = checksum(snapshot / "operator.json")
    assert checksum(recovered / "operator.json") == archived_key_hash
    with sync_playwright() as pw, chromium(pw, args=["--autoplay-policy=no-user-gesture-required"]) as browser:
        with ExitStack() as stack:
            target, base = serve(stack, recovered, original_key)
            assert target.get(control, headers=source_auth).json["ready"]
            assert target.get(watch).status_code == 200 and "protectedPlayback" not in target.get(watch).text
            assert target.get(clear_path).status_code == 404
            shelf = target.get("/api/library/brand-kits", headers=source_auth).json
            assert shelf["kits"] == [kit] and shelf["logos"].get(kit["style"]["logo"])
            if font:
                assert target.get("/api/library/brand-kits/font/" + kit["style"]["custom_font"], headers=source_auth).data == font
            previous_license = view(browser, base, watch)
        with ExitStack() as stack:
            target, base = serve(stack, rotated, destination_key)
            assert target.get(control, headers=source_auth).status_code == 403
            assert target.get(clear_path).status_code == 404
            assert view(browser, base, watch, denial=True) == previous_license
            rotated_action = target.put(control, headers=destination_auth, json={"action": "rotate"})
            assert rotated_action.status_code == 200, rotated_action.text
            wait_ready(target, control, destination_auth)
            assert view(browser, base, watch) != previous_license
            assert target.get(clear_path).status_code == 404
    assert checksum(snapshot / "snapshot.json") == snapshot_hash
    assert checksum(snapshot / "operator.json") == archived_key_hash
    assert all(checksum(snapshot / file) == digest for file, digest in
               json.loads((snapshot / "snapshot.json").read_text(encoding="utf-8")).items())
