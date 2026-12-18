"""Regression locks for Group 1 items already landed before 0.5.0."""

from pathlib import Path

import team_branding

ROOT = Path(__file__).resolve().parents[1]


def test_workspace_logo_limit_is_single_shared_constant():
    assert team_branding.LOGO_BYTES == 5_000_000
    desktop = (ROOT / "desktop_service.py").read_text(encoding="utf-8")
    assert "team_branding.LOGO_BYTES" in desktop
    assert "CREATION_LOGO_BYTES" not in desktop
    template = (ROOT / "templates" / "desktop.html").read_text(encoding="utf-8")
    assert "logo_bytes" in template and "logo_mb" in template


def test_viewer_account_and_watch_render_audio_and_follow_preferences():
    account = (ROOT / "templates" / "viewer_account.html").read_text(encoding="utf-8")
    assert 'name="muted"' in account
    watch = (ROOT / "templates" / "library_watch.html").read_text(encoding="utf-8")
    assert "options.muted" in watch
    save = (ROOT / "templates" / "save_video.html").read_text(encoding="utf-8")
    assert "follow_creator.html" in save and "allow_follow" in save


def test_trash_purge_route_and_console_control_exist():
    trash = (ROOT / "library_trash.py").read_text(encoding="utf-8")
    assert "/api/library/recently-deleted/" in trash and "library_purge" in trash
    console = (ROOT / "static" / "ui" / "library_console.js").read_text(encoding="utf-8")
    assert "purge" in console.lower()


def test_translation_export_includes_batches_and_slack_has_collection_topic():
    export = (ROOT / "export_institution.py").read_text(encoding="utf-8")
    assert "subtitle_translation_batches" in export
    slack = (ROOT / "folder_slack.py").read_text(encoding="utf-8")
    assert '"collection": "A video was added to a collection."' in slack
    assert "collection" in slack.lower()
