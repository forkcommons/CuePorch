"""Edit a saved subtitle track and export the edited cues as WebVTT."""

from contextlib import ExitStack
import io
import json
import secrets

import pytest

from institution import create_app
from installed_versions import generate_replacement
import subtitles


@pytest.fixture
def language_station(tmp_path, monkeypatch):
    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(
        json.dumps({"institution": "station", "schema": 1, "works": []}), encoding="utf8"
    )
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator}
    app = create_app(root, tmp_path / "station.sqlite", operator, "station")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        yield app.test_client(), auth


def test_edit_cues_and_export_webvtt(language_station, tmp_path):
    client, auth = language_station
    clip = generate_replacement(tmp_path / "language.mp4")
    with clip.open("rb") as source:
        upload = client.post(
            "/api/library/uploads",
            headers=auth,
            data={"file": (source, clip.name), "upload_id": secrets.token_hex(16)},
        )
    assert upload.status_code == 201, upload.text
    work = "/api/library/work/" + upload.json["id"]
    languages = work + "/languages"
    version = client.get(languages, headers=auth).json["version"]
    original = (
        b"WEBVTT\n\n"
        b"00:00:00.500 --> 00:00:02.000\nFirst cue\n\n"
        b"00:00:02.500 --> 00:00:04.000\nSecond cue\n"
    )
    saved = client.post(
        languages,
        headers=auth,
        data={
            "track": (io.BytesIO(original), "en.vtt"),
            "version": version,
            "language": "en",
            "kind": "subtitles",
        },
    )
    assert saved.status_code == 200, saved.text

    track = client.get(languages + "/en", headers=auth).json
    assert [cue["text"] for cue in track["cues"]] == ["First cue", "Second cue"]
    track["cues"][0]["text"] = "Edited first cue"
    edited = client.put(
        languages + "/en",
        headers=auth,
        json={"version": track["version"], "revision": track["revision"], "cues": track["cues"]},
    )
    assert edited.status_code == 200, edited.text

    current = client.get(languages + "/en", headers=auth).json
    assert current["revision"] != track["revision"]
    assert [(cue["text"], cue["start"], cue["end"]) for cue in current["cues"]] == [
        ("Edited first cue", 500, 2000),
        ("Second cue", 2500, 4000),
    ]

    exported = client.get(languages + "/en?download=1", headers=auth)
    assert exported.status_code == 200
    assert exported.mimetype == "text/vtt"
    assert "attachment" in exported.headers["Content-Disposition"]
    assert "en.vtt" in exported.headers["Content-Disposition"]
    assert [(cue["text"], cue["start"], cue["end"]) for cue in subtitles.parse(exported.data, "vtt")] == [
        ("Edited first cue", 500, 2000),
        ("Second cue", 2500, 4000),
    ]

    stale = client.put(
        languages + "/en",
        headers=auth,
        json={"version": current["version"], "revision": track["revision"], "cues": current["cues"]},
    )
    assert stale.status_code == 409
    assert client.get(languages + "/en", headers=auth).json["revision"] == current["revision"]
