import hashlib
import json
import secrets
import sqlite3
from contextlib import ExitStack, closing
from unittest.mock import patch

import pytest

from institution import create_app
from export_institution import export


# Minimal valid 2-frame animated GIF89a -- the same shape FFmpeg emits for a
# tiny color source (0.3s @ 10 fps, 1x1, alternating black/white frames).
GIF_CONTENT = (
    b"GIF89a"
    b"\x01\x00\x01\x00"                          # logical screen 1x1
    b"\x80\x00\x00"                              # global color table, 2 entries
    b"\x00\x00\x00"                              # index 0: black
    b"\xff\xff\xff"                              # index 1: white
    b"\x21\xf9\x04\x00\x0a\x00\x00\x00"          # GCE frame 1, delay=100ms
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"  # image descriptor 1
    b"\x02\x02\x44\x01\x00"                      # LZW: Clear, 0, End (black)
    b"\x21\xf9\x04\x00\x0a\x00\x00\x00"          # GCE frame 2, delay=100ms
    b"\x2c\x00\x00\x00\x00\x01\x00\x01\x00\x00"  # image descriptor 2
    b"\x02\x02\x4c\x01\x00"                      # LZW: Clear, 1, End (white)
    b"\x3b"                                      # trailer
)
GIF_SHA256 = hashlib.sha256(GIF_CONTENT).hexdigest()
GIF_SIZE = len(GIF_CONTENT)


def _seed_email_gifs(db_path):
    """Store the same GIF bytes under two distinct id/work/version/timing rows."""
    with closing(sqlite3.connect(str(db_path))) as con, con:
        con.execute(
            "INSERT INTO library_email_gif "
            "(id, work, version, start_ms, end_ms, bytes) "
            "VALUES (?,?,?,?,?,?)",
            ("gif-a", "work-alpha", "v1", 0, 300, GIF_CONTENT),
        )
        con.execute(
            "INSERT INTO library_email_gif "
            "(id, work, version, start_ms, end_ms, bytes) "
            "VALUES (?,?,?,?,?,?)",
            ("gif-b", "work-beta", "v2", 150, 450, GIF_CONTENT),
        )


@pytest.fixture
def env(tmp_path):
    """Create a real app/DB via create_app and tear down workers before tmp removal."""
    collection = tmp_path / "collection"
    collection.mkdir()
    (collection / "manifest.json").write_text(
        json.dumps({"schema": 1, "institution": "station", "works": []}),
        encoding="utf-8",
    )
    (collection / "objects").mkdir()
    db_path = tmp_path / "data.db"
    secret = secrets.token_urlsafe(32)

    with patch("institution.library_worker.start", return_value=lambda: None):
        with ExitStack() as cleanup:
            app = create_app(collection, db_path, secret, "station")
            for name, stop in app.extensions.items():
                if name.startswith("stop_"):
                    cleanup.callback(stop)
            yield tmp_path, collection, db_path


def test_portable_email_gifs_export(env):
    tmp_path, collection, db_path = env
    _seed_email_gifs(db_path)

    target = tmp_path / "export"
    export(collection, db_path, target)

    rights = json.loads(
        (target / "rights-and-routes.json").read_text(encoding="utf-8")
    )
    sha_map = json.loads(
        (target / "SHA256.json").read_text(encoding="utf-8")
    )

    entries = rights["library_email_gif"]
    assert len(entries) == 2
    by_id = {e["id"]: e for e in entries}
    assert set(by_id) == {"gif-a", "gif-b"}

    # Each row retains its own identity, version, and timing.
    a = by_id["gif-a"]
    assert a["work"] == "work-alpha"
    assert a["version"] == "v1"
    assert a["start_ms"] == 0
    assert a["end_ms"] == 300
    assert a["sha256"] == GIF_SHA256
    assert a["size"] == GIF_SIZE

    b = by_id["gif-b"]
    assert b["work"] == "work-beta"
    assert b["version"] == "v2"
    assert b["start_ms"] == 150
    assert b["end_ms"] == 450
    assert b["sha256"] == GIF_SHA256
    assert b["size"] == GIF_SIZE

    # Same bytes => deduplicated to a single on-disk file and single path.
    assert a["path"] == b["path"]
    gif_files = list((target / "email-previews").glob("*.gif"))
    assert len(gif_files) == 1
    assert gif_files[0].name == GIF_SHA256 + ".gif"
    assert gif_files[0].read_bytes() == GIF_CONTENT
    assert a["path"] == gif_files[0].relative_to(target).as_posix()

    # Manifest SHA256 binds the referenced path to the digest.
    assert sha_map[a["path"]] == GIF_SHA256


def test_portable_email_gifs_corrupt_fails(env):
    tmp_path, collection, db_path = env
    _seed_email_gifs(db_path)
    with closing(sqlite3.connect(str(db_path))) as con, con:
        con.execute(
            "UPDATE library_email_gif SET bytes = ? WHERE id = ?",
            (b"definitely-not-a-gif-payload", "gif-a"),
        )

    target = tmp_path / "corrupt"
    with pytest.raises(ValueError):
        export(collection, db_path, target)
    assert not target.exists()


def test_portable_email_gifs_missing_table(env):
    """Simulate a historical DB by dropping the optional GIF table."""
    tmp_path, collection, db_path = env
    _seed_email_gifs(db_path)
    with closing(sqlite3.connect(str(db_path))) as con, con:
        con.execute("DROP TABLE library_email_gif")

    target = tmp_path / "historical"
    export(collection, db_path, target)

    rights = json.loads(
        (target / "rights-and-routes.json").read_text(encoding="utf-8")
    )
    assert "library_email_gif" not in rights
