import hashlib
import json
import secrets
import sqlite3
from contextlib import ExitStack, closing
from unittest.mock import patch

import pytest

from institution import create_app
from export_institution import export


PNG_CONTENT = b"\x89PNG\r\n\x1a\n" + (b"synthetic-pixels-" * 32)
PNG_SHA256 = hashlib.sha256(PNG_CONTENT).hexdigest()

PASSWORD_MARKER = "MARKER_PASSWORD_DO_NOT_LEAK_9f3a1c"
INVENTORY_MARKER = "MARKER_INVENTORY_DO_NOT_LEAK_7c2b8e"


def test_portable_showcase_export(tmp_path):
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

            # ---- Seed the real SQLite schema ------------------------------
            settings = {
                "title": "Test Showcase Title",
                "visibility": "public",
                "videos": ["b", "a"],
                "logo": PNG_SHA256,
                "channel_cover": PNG_SHA256,
            }
            with closing(sqlite3.connect(str(db_path))) as con, con:
                con.execute(
                    "INSERT INTO video_showcase "
                    "(id, slug, revision, settings, password, created) "
                    "VALUES (?,?,?,?,?,?)",
                    (
                        "s",
                        "showcase-one",
                        1,
                        json.dumps(settings),
                        PASSWORD_MARKER,
                        "2024-01-01T00:00:00Z",
                    ),
                )
                con.execute(
                    "INSERT INTO video_showcase_migration "
                    "(source, showcase, inventory) VALUES (?,?,?)",
                    ("/albums/1", "s", json.dumps(["item-a", INVENTORY_MARKER])),
                )
                con.execute(
                    "INSERT INTO review_logo (digest, mime, content) VALUES (?,?,?)",
                    (PNG_SHA256, "image/png", PNG_CONTENT),
                )
                con.execute(
                    "INSERT INTO channel_playback_grant "
                    "(channel_id, work, privacy_revision, revision, approval, access) "
                    "VALUES (?,?,?,?,?,?)",
                    ("s", "b", 1, 1, "approved", "public"),
                )

            # ---- Happy path ----------------------------------------------
            target1 = tmp_path / "export1"
            export(collection, db_path, target1)

            rights = json.loads(
                (target1 / "rights-and-routes.json").read_text(encoding="utf-8")
            )
            sha_map = json.loads(
                (target1 / "SHA256.json").read_text(encoding="utf-8")
            )

            # Concrete dict fields on the parsed rights document.
            assert rights["video_showcase"][0]["settings"]["videos"] == ["b", "a"]
            assert rights["video_showcase_migration"] == [
                {"source": "/albums/1", "showcase": "s"}
            ]
            assert rights["channel_playback_grant"][0]["approval"] == "approved"

            # Secrets/markers must not appear in the parsed export.
            assert "password" not in rights["video_showcase"][0]
            assert "inventory" not in rights["video_showcase_migration"][0]
            rights_text = json.dumps(rights)
            assert PASSWORD_MARKER not in rights_text
            assert INVENTORY_MARKER not in rights_text

            # SHA256.json lookup by the path recorded under showcase_artwork,
            # and integrity of the referenced bytes.
            artwork = rights["showcase_artwork"]
            assert PNG_SHA256 in artwork
            rel_path = artwork[PNG_SHA256]["path"]
            assert sha_map[rel_path] == PNG_SHA256
            exported_bytes = (target1 / rel_path).read_bytes()
            assert hashlib.sha256(exported_bytes).hexdigest() == PNG_SHA256

            # ---- Tamper branch -------------------------------------------
            with closing(sqlite3.connect(str(db_path))) as con, con:
                con.execute(
                    "UPDATE review_logo SET content = ? WHERE digest = ?",
                    (b"tampered-content", PNG_SHA256),
                )

            target2 = tmp_path / "export2"
            with pytest.raises(ValueError):
                export(collection, db_path, target2)
            assert not target2.exists()
