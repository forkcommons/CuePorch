"""Verify schema v2 pre-migration backup, forward-incompatibility guard, and real v0.9.0 rollback."""

from contextlib import ExitStack, closing
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tarfile

import pytest

from installed_versions import generate_replacement
from institution import SCHEMA_VERSION, create_app


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _stop_all(app, cleanup):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            cleanup.callback(stop)


def _setup_collection(tmp_path: Path, institution="station"):
    collection = tmp_path / "collection"
    (collection / "objects").mkdir(parents=True, exist_ok=True)
    manifest = collection / "manifest.json"
    manifest.write_text(
        json.dumps({"institution": institution, "schema": 1, "works": []}),
        encoding="utf8",
    )
    return collection, manifest


def _configure_env(monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setenv("CUEPORCH_PEERTUBE_ORIGIN", "")
    monkeypatch.setenv("CUEPORCH_AUTO_BACKFILL_POSTERS", "0")
    monkeypatch.setattr("institution.library_worker.start", lambda *args: None)


def _create_legacy_db(db_path: Path, *, user_version: int, institution="station", org_db_path: Path | None = None):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as con, con:
        con.execute("PRAGMA journal_mode=DELETE")
        con.execute("CREATE TABLE owner(institution TEXT PRIMARY KEY)")
        con.execute("INSERT INTO owner VALUES(?)", (institution,))
        con.execute("CREATE TABLE library_folder(id TEXT PRIMARY KEY, name TEXT NOT NULL, color TEXT, parent TEXT)")
        con.execute("INSERT INTO library_folder VALUES('f1', 'Council Archives', '#123456', NULL)")
        con.execute(f"PRAGMA user_version={int(user_version)}")
    if org_db_path is not None:
        with closing(sqlite3.connect(org_db_path)) as org, org:
            org.execute("PRAGMA journal_mode=DELETE")
            org.execute("CREATE TABLE org_marker(id INTEGER PRIMARY KEY, label TEXT NOT NULL)")
            org.execute("INSERT INTO org_marker VALUES(1, 'Civic Media Org')")


def _verify_backup_dir(backup_dir: Path, expected_files: list[str], expected_version: int, db_name: str, *, expect_folder_f1: bool = True):
    assert backup_dir.is_dir()
    sums_path = backup_dir / "SHA256SUMS.txt"
    assert sums_path.is_file()
    recorded = {}
    for line in sums_path.read_text(encoding="utf8").splitlines():
        if not line.strip():
            continue
        digest, name = line.split("  ", 1)
        recorded[name] = digest
        target = backup_dir / name
        assert target.is_file(), f"Missing backed-up file {name}"
        assert _sha256(target) == digest, f"Checksum mismatch for {name}"
    assert set(expected_files) == set(recorded.keys())
    with closing(sqlite3.connect(backup_dir / db_name)) as con:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        assert integrity == ["ok"]
        assert con.execute("PRAGMA user_version").fetchone()[0] == expected_version
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "library_upload_session" not in tables
        if expect_folder_f1:
            row = con.execute("SELECT name FROM library_folder WHERE id='f1'").fetchone()
            assert row and row[0] == "Council Archives"


def _extract_v090(dest: Path):
    repo_root = Path(__file__).resolve().parent.parent
    check_tag = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--verify", "--quiet", "refs/tags/v0.9.0"],
        capture_output=True,
    )
    if check_tag.returncode != 0:
        subprocess.run(
            [
                "git",
                "-C",
                str(repo_root),
                "fetch",
                "--depth=1",
                "--no-tags",
                "origin",
                "refs/tags/v0.9.0:refs/tags/v0.9.0",
            ],
            capture_output=True,
            check=True,
        )
    result = subprocess.run(
        ["git", "-C", str(repo_root), "archive", "--format=tar", "v0.9.0"],
        capture_output=True,
        check=True,
    )
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
        archive.extractall(dest, filter="data")


def test_fresh_empty_db_skips_backup_and_initializes_schema_v2(tmp_path, monkeypatch):
    assert SCHEMA_VERSION == 2
    _configure_env(monkeypatch)
    collection, _ = _setup_collection(tmp_path)
    database = tmp_path / "data" / "institution.sqlite"
    database.parent.mkdir(parents=True)
    operator = secrets.token_urlsafe(32)
    with ExitStack() as cleanup:
        app = create_app(collection, database, operator, "station")
        _stop_all(app, cleanup)
    assert not (database.parent / "backups").exists()
    with closing(sqlite3.connect(database)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "library_upload_session" in tables
        assert "library_upload_session_chunk" in tables


def test_schema_v1_and_organization_sqlite_backed_up_before_migration(tmp_path, monkeypatch):
    _configure_env(monkeypatch)
    data_dir = tmp_path / "data"
    collection, manifest = _setup_collection(data_dir)
    database = data_dir / "institution.sqlite"
    org_db = data_dir / "organization.sqlite"
    _create_legacy_db(database, user_version=1, org_db_path=org_db)
    pre_manifest_bytes = manifest.read_bytes()
    pre_db_journal = None
    with closing(sqlite3.connect(database)) as con:
        pre_db_journal = con.execute("PRAGMA journal_mode").fetchone()[0]
    operator = secrets.token_urlsafe(32)

    with ExitStack() as cleanup:
        app = create_app(collection, database, operator, "station")
        _stop_all(app, cleanup)

    backup_dirs = sorted((data_dir / "backups").glob("pre-schema-2-*"))
    assert len(backup_dirs) == 1
    backup_dir = backup_dirs[0]
    _verify_backup_dir(
        backup_dir,
        expected_files=["institution.sqlite", "organization.sqlite", "manifest.json"],
        expected_version=1,
        db_name="institution.sqlite",
    )
    # Confirm backup reflects pre-migration state (before WAL mode or new schema script).
    with closing(sqlite3.connect(backup_dir / "institution.sqlite")) as con:
        assert con.execute("PRAGMA journal_mode").fetchone()[0] == pre_db_journal
    with closing(sqlite3.connect(backup_dir / "organization.sqlite")) as org:
        assert [r[0] for r in org.execute("PRAGMA integrity_check").fetchall()] == ["ok"]
        assert org.execute("SELECT label FROM org_marker WHERE id=1").fetchone()[0] == "Civic Media Org"
    assert (backup_dir / "manifest.json").read_bytes() == pre_manifest_bytes

    # Confirm live DB upgraded cleanly to schema v2 with existing data preserved.
    with closing(sqlite3.connect(database)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2
        assert con.execute("SELECT name FROM library_folder WHERE id='f1'").fetchone()[0] == "Council Archives"
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "library_upload_session" in tables


def test_wal_source_pre_migration_backup_leaves_no_sidecars_and_sets_private_perms(tmp_path, monkeypatch):
    _configure_env(monkeypatch)
    data_dir = tmp_path / "data"
    collection, _ = _setup_collection(data_dir)
    database = data_dir / "institution.sqlite"
    org_db = data_dir / "organization.sqlite"
    _create_legacy_db(database, user_version=1, org_db_path=org_db)
    for db_file in (database, org_db):
        with closing(sqlite3.connect(db_file)) as con, con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"

    operator = secrets.token_urlsafe(32)
    with ExitStack() as cleanup:
        app = create_app(collection, database, operator, "station")
        _stop_all(app, cleanup)

    backup_dirs = sorted((data_dir / "backups").glob("pre-schema-2-*"))
    assert len(backup_dirs) == 1
    backup_dir = backup_dirs[0]
    _verify_backup_dir(
        backup_dir,
        expected_files=["institution.sqlite", "organization.sqlite", "manifest.json"],
        expected_version=1,
        db_name="institution.sqlite",
    )
    assert not any(p.name.endswith(("-wal", "-shm")) for p in backup_dir.iterdir())
    for db_name in ("institution.sqlite", "organization.sqlite"):
        with closing(sqlite3.connect((backup_dir / db_name).resolve().as_uri() + "?mode=ro", uri=True)) as con:
            assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
            assert [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()] == ["ok"]
    assert not any(p.name.endswith(("-wal", "-shm")) for p in backup_dir.iterdir())
    if os.name == "posix":
        assert backup_dir.stat().st_mode & 0o777 == 0o700
        for entry in backup_dir.iterdir():
            assert entry.stat().st_mode & 0o777 == 0o600


def test_schema_v0_existing_db_backed_up_before_migration(tmp_path, monkeypatch):
    _configure_env(monkeypatch)
    data_dir = tmp_path / "data"
    collection, _ = _setup_collection(data_dir)
    database = data_dir / "institution.sqlite"
    _create_legacy_db(database, user_version=0)
    operator = secrets.token_urlsafe(32)

    with ExitStack() as cleanup:
        app = create_app(collection, database, operator, "station")
        _stop_all(app, cleanup)

    backup_dirs = sorted((data_dir / "backups").glob("pre-schema-2-*"))
    assert len(backup_dirs) == 1
    _verify_backup_dir(
        backup_dirs[0],
        expected_files=["institution.sqlite", "manifest.json"],
        expected_version=0,
        db_name="institution.sqlite",
    )
    with closing(sqlite3.connect(database)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2


def test_failed_backup_aborts_startup_and_leaves_db_untouched(tmp_path, monkeypatch):
    _configure_env(monkeypatch)
    data_dir = tmp_path / "data"
    collection, _ = _setup_collection(data_dir)
    database = data_dir / "institution.sqlite"
    _create_legacy_db(database, user_version=1)
    # Block creation of backups/ deterministically on Windows and POSIX.
    (data_dir / "backups").write_text("not-a-directory", encoding="utf8")
    before_sha = _sha256(database)
    operator = secrets.token_urlsafe(32)

    with pytest.raises(RuntimeError, match="Pre-migration backup failed"):
        create_app(collection, database, operator, "station")

    assert _sha256(database) == before_sha
    assert not (data_dir / "institution.sqlite-wal").exists()
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "library_upload_session" not in tables


def test_schema_v3_refused_and_left_byte_identical(tmp_path, monkeypatch):
    _configure_env(monkeypatch)
    data_dir = tmp_path / "data"
    collection, _ = _setup_collection(data_dir)
    database = data_dir / "institution.sqlite"
    _create_legacy_db(database, user_version=3)
    before_sha = _sha256(database)
    operator = secrets.token_urlsafe(32)

    with pytest.raises(RuntimeError, match="newer than supported version 2"):
        create_app(collection, database, operator, "station")

    assert _sha256(database) == before_sha
    assert not (data_dir / "institution.sqlite-wal").exists()
    assert not (data_dir / "institution.sqlite-shm").exists()
    assert not (data_dir / "backups").exists()


def test_real_v090_rollback_opens_library_and_plays_video(tmp_path, monkeypatch):
    v090_dir = tmp_path / "v090"
    _extract_v090(v090_dir)
    data_dir = tmp_path / "data"
    collection, manifest = _setup_collection(data_dir)
    database = data_dir / "institution.sqlite"
    operator = secrets.token_urlsafe(32)
    clip = generate_replacement(tmp_path / "seed.mp4", width=320)

    seed_script = """
import json, os, sys, uuid
from contextlib import ExitStack
from pathlib import Path
import institution

collection = Path(sys.argv[1])
database = Path(sys.argv[2])
operator = sys.argv[3]
clip = Path(sys.argv[4])
os.environ["CUEPORCH_PUBLIC_URL"] = ""
os.environ["CUEPORCH_PEERTUBE_ORIGIN"] = ""
os.environ["CUEPORCH_AUTO_BACKFILL_POSTERS"] = "0"
institution.library_worker.start = lambda *args: None
auth = {"Authorization": "Bearer " + operator}
with ExitStack() as stack:
    app = institution.create_app(collection, database, operator, "station")
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)
    client = app.test_client()
    with clip.open("rb") as stream:
        resp = client.post(
            "/api/library/uploads",
            headers=auth,
            data={"upload_id": str(uuid.uuid4()), "file": (stream, "Pre Upgrade Clip.mp4")},
        )
    assert resp.status_code == 201, resp.get_data(as_text=True)
    uid = resp.get_json()["id"]
    pub = client.put(
        f"/api/library/work/{uid}/privacy",
        headers=auth,
        json={"visibility": "public", "embed": "anywhere"},
    )
    assert pub.status_code == 200, pub.get_data(as_text=True)
    print(json.dumps({"uid": uid}))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(v090_dir)
    seeded = subprocess.run(
        [sys.executable, "-c", seed_script, str(collection), str(database), operator, str(clip)],
        cwd=str(v090_dir),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    uid = json.loads(seeded.stdout.strip().splitlines()[-1])["uid"]

    # Upgrade live v0.9.0 database using current v1.0.0 code.
    _configure_env(monkeypatch)
    with ExitStack() as cleanup:
        app = create_app(collection, database, operator, "station")
        _stop_all(app, cleanup)
        client = app.test_client()
        created = client.post(
            "/api/library/folders",
            headers={"Authorization": "Bearer " + operator},
            json={"name": "After Upgrade", "color": "#abcdef"},
        )
        assert created.status_code == 201

    with closing(sqlite3.connect(database)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2

    backup_dirs = sorted((data_dir / "backups").glob("pre-schema-2-*"))
    assert len(backup_dirs) == 1
    backup_dir = backup_dirs[0]
    _verify_backup_dir(
        backup_dir,
        expected_files=["institution.sqlite", "manifest.json"],
        expected_version=1,
        db_name="institution.sqlite",
        expect_folder_f1=False,
    )

    # Restore pre-migration backup (removing WAL/SHM sidecars).
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(database) + suffix)
        sidecar.unlink(missing_ok=True)
    shutil.copy2(backup_dir / "institution.sqlite", database)
    shutil.copy2(backup_dir / "manifest.json", manifest)

    # Run actual v0.9.0 code against the restored backup and prove playback works.
    verify_script = r"""
import json, os, re, sqlite3, sys
from contextlib import ExitStack, closing
from pathlib import Path
import institution

collection = Path(sys.argv[1])
database = Path(sys.argv[2])
operator = sys.argv[3]
uid = sys.argv[4]
os.environ["CUEPORCH_PUBLIC_URL"] = ""
os.environ["CUEPORCH_PEERTUBE_ORIGIN"] = ""
os.environ["CUEPORCH_AUTO_BACKFILL_POSTERS"] = "0"
institution.library_worker.start = lambda *args: None
auth = {"Authorization": "Bearer " + operator}
with ExitStack() as stack:
    app = institution.create_app(collection, database, operator, "station")
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)
    with closing(sqlite3.connect(database)) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 1
    client = app.test_client()
    folders = client.get("/api/library/folders", headers=auth)
    assert folders.status_code == 200
    assert all(f["name"] != "After Upgrade" for f in folders.get_json())
    listing = client.get("/api/library", headers=auth)
    assert listing.status_code == 200, listing.get_data(as_text=True)
    items = listing.get_json()
    if isinstance(items, dict):
        items = items.get("items", [])
    assert any(item["id"] == uid for item in items)
    watch = client.get(f"/watch/work/{uid}")
    assert watch.status_code == 200, watch.get_data(as_text=True)
    html = watch.get_data(as_text=True)
    match = (
        re.search(r'<video[^>]*?\bsrc="([^"]+)"', html, re.DOTALL)
        or re.search(r'<source[^>]*?\bsrc="([^"]+)"', html, re.DOTALL)
    )
    assert match, f"No video src found on watch page: {html[:800]}"
    media_url = match.group(1).split("#", 1)[0]
    media = client.get(media_url)
    assert media.status_code == 200, f"Media returned {media.status_code} for {media_url}"
    assert len(media.data) > 1000
    assert b"ftyp" in media.data[:64]
    print(json.dumps({"ok": True, "media_url": media_url, "bytes": len(media.data)}))
"""
    checked = subprocess.run(
        [sys.executable, "-c", verify_script, str(collection), str(database), operator, uid],
        cwd=str(v090_dir),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    outcome = json.loads(checked.stdout.strip().splitlines()[-1])
    assert outcome["ok"] is True
    assert outcome["bytes"] > 1000
