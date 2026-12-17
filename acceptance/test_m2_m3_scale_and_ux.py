"""Verify M2 (catalog cache, DRM key custody, schema version) and M3 (init_owner, quickstarts, diagnostics)."""

from contextlib import ExitStack, closing
import hmac
import json
from pathlib import Path
from secrets import token_bytes, token_urlsafe
import sqlite3
import sys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import init_owner
from institution import create_app
import library_protected_media


def _stop_app(stack, app):
    for name, stop in app.extensions.items():
        if name.startswith("stop_") and callable(stop):
            stack.callback(stop)


def _init_workspace(tmp_path, name="station"):
    root = tmp_path / name
    (root / "objects").mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps({"institution": name, "schema": 1, "works": []}),
        encoding="utf-8",
    )
    return root, tmp_path / f"{name}.sqlite"


def test_manifest_cache_invalidation_and_schema_version(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root, db_path = _init_workspace(tmp_path)
    operator = token_urlsafe(32)
    app = create_app(root, db_path, operator, "station")
    with ExitStack() as stack:
        _stop_app(stack, app)
        with closing(sqlite3.connect(db_path)) as con:
            assert con.execute("PRAGMA user_version").fetchone()[0] >= 1

        client = app.test_client()
        headers = {"Authorization": "Bearer " + operator}
        assert client.get("/api/library", headers=headers).json == []

        updated = {
            "institution": "station",
            "schema": 1,
            "works": [
                {
                    "id": "11111111-1111-4111-8111-111111111111",
                    "title": "Pilot Clip",
                    "provider": "local",
                    "source_url": "https://example.invalid/clip",
                    "disposition": "local",
                    "files": [],
                }
            ],
        }
        (root / "manifest.json").write_text(json.dumps(updated), encoding="utf-8")
        res = client.get("/api/library", headers=headers)
        assert res.status_code == 200
        assert len(res.json) == 1
        assert res.json[0]["title"] == "Pilot Clip"


def test_protected_media_key_custody_survives_operator_rotation(tmp_path, monkeypatch):
    monkeypatch.delenv("CUEPORCH_MEDIA_KEY", raising=False)
    root, db_path = _init_workspace(tmp_path)
    op1 = token_urlsafe(32)
    op2 = token_urlsafe(32)

    # Default mode does not auto-create an unbacked-up .media-key sidecar
    pm_default = library_protected_media.ProtectedMedia(None, root, db_path, op1, "https://watch.example.org")
    assert not pm_default.media_key_path.exists()
    legacy_sealed = pm_default.seal_provider(b"legacy-token", "widevine", "license", "work-1", "gen-1", "src-1", b"kid-1234")

    # Dedicated CUEPORCH_MEDIA_KEY env var survives operator rotation and still decrypts legacy_sealed
    monkeypatch.setenv("CUEPORCH_MEDIA_KEY", token_urlsafe(32))
    pm_env1 = library_protected_media.ProtectedMedia(None, root, db_path, op1, "https://watch.example.org")
    assert pm_env1.open_provider(legacy_sealed, "widevine", "license", "work-1", "gen-1", "src-1", b"kid-1234") == b"legacy-token"
    env_sealed = pm_env1.seal_provider(b"env-secret-token", "widevine", "license", "work-1", "gen-1", "src-1", b"kid-1234")
    pm_env2 = library_protected_media.ProtectedMedia(None, root, db_path, op2, "https://watch.example.org")
    assert pm_env2.open_provider(env_sealed, "widevine", "license", "work-1", "gen-1", "src-1", b"kid-1234") == b"env-secret-token"

    # Dedicated .media-key file beside db_path survives operator rotation
    monkeypatch.delenv("CUEPORCH_MEDIA_KEY", raising=False)
    pm_default.media_key_path.write_text(token_urlsafe(32), encoding="utf-8")
    pm_file1 = library_protected_media.ProtectedMedia(None, root, db_path, op1, "https://watch.example.org")
    file_sealed = pm_file1.seal_provider(b"file-secret-token", "widevine", "license", "work-1", "gen-1", "src-1", b"kid-1234")
    pm_file2 = library_protected_media.ProtectedMedia(None, root, db_path, op2, "https://watch.example.org")
    assert pm_file2.open_provider(file_sealed, "widevine", "license", "work-1", "gen-1", "src-1", b"kid-1234") == b"file-secret-token"


def test_init_owner_cli_bootstraps_and_prevents_duplicates(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "station"
    db_path = tmp_path / "station.sqlite"
    monkeypatch.setenv("CUEPORCH_OWNER_PASSWORD", "CorrectHorseBatteryStaple123")

    rc = init_owner.main([
        str(root), str(db_path), "station",
        "--email", "Owner@Example.ORG", "--name", "Station Owner",
    ])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["email"] == "owner@example.org"

    with closing(sqlite3.connect(db_path)) as con:
        row = con.execute("SELECT email, role FROM team_member WHERE removed IS NULL").fetchone()
        assert row == ("owner@example.org", "owner")

    rc2 = init_owner.main([
        str(root), str(db_path), "station",
        "--email", "second@example.org", "--name", "Second Owner",
    ])
    assert rc2 == 1
    err = json.loads(capsys.readouterr().err)
    assert err["ok"] is False


def test_quickstarts_and_desktop_diagnostics_route():
    assert (ROOT / "docs" / "quickstart-desktop.md").is_file()
    assert (ROOT / "docs" / "quickstart-server.md").is_file()
    desktop_src = (ROOT / "desktop_service.py").read_text(encoding="utf-8")
    assert "/desktop/api/diagnostics" in desktop_src
    assert "cueporch_desktop" in desktop_src
    assert "[REDACTED]" in desktop_src
