"""Brand-kit font checks using single-glyph fonts released under CC0-1.0."""

from contextlib import ExitStack
import hashlib
from io import BytesIO
import json
from pathlib import Path
import secrets
import sqlite3

from PIL import Image
import pytest

from institution import create_app
from team_brand_kits import FONT_BYTES


KITS = "/api/library/brand-kits"
PREVIEW = "/api/library/timeline-texts/preview"
PROBE = "\ue001"


@pytest.fixture
def station(tmp_path, monkeypatch):
    root = tmp_path / "collection"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps(dict(institution="Test", schema=1, works=[])))
    for worker in ("library_worker", "library_caption_jobs", "review_push"):
        monkeypatch.setattr(f"institution.{worker}.start", lambda *args, **kwargs: None)
    database = tmp_path / "institution.sqlite"
    operator = secrets.token_urlsafe(32)
    app = create_app(root, database, operator, "Test")
    with ExitStack() as cleanup:
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                cleanup.callback(stop)
        yield app.test_client(), {"Authorization": "Bearer " + operator}, database


def upload_data(filename, content, **settings):
    return {"font": (BytesIO(content), filename), "settings": json.dumps(settings)}


def font_fixture(extension):
    return (Path(__file__).with_name("fixtures") / f"brand-font-block.{extension}").read_bytes()


@pytest.mark.parametrize("extension", ["ttf", "otf"])
def test_private_brand_font_and_pinned_preview(station, extension):
    client, auth, database = station
    font = font_fixture(extension)
    digest = hashlib.sha256(font).hexdigest()
    font_url = f"{KITS}/font/{digest}"
    data = upload_data(f"probe.{extension}", font, name="Custom", style={"font": "mono"})
    response = client.post(KITS, headers=auth, data=data)
    assert response.status_code == 201, response.text
    kit = response.json
    assert kit["style"]["custom_font"] == digest and kit["style"]["font"] == "mono"
    assert client.get(font_url).status_code == 403
    response = client.get(font_url, headers=auth)
    assert response.mimetype == "font/" + extension and response.data == font
    assert response.cache_control.private and response.cache_control.no_store
    assert response.headers["X-Content-Type-Options"] == "nosniff"

    kit_url = KITS + "/" + kit["id"]
    stale = upload_data(f"probe.{extension}", font, name="Stale", revision="stale", style={})
    assert client.put(kit_url, data=stale, headers=auth).status_code == 409
    revised = client.put(kit_url, json={"name": "Built-in", "revision": kit["revision"],
                                       "style": {"font": "serif", "custom_font": None}}, headers=auth)
    assert revised.status_code == 200 and "custom_font" not in revised.json["style"]
    assert client.delete(kit_url, json={"revision": revised.json["revision"]}, headers=auth).status_code == 204

    preview = {"ratio": "16:9", "text": [{"text": PROBE, "font": "brand"}]}
    assert client.post(PREVIEW, json=preview, headers=auth).status_code == 422
    assert client.post(PREVIEW, json=preview | {"brand": revised.json}, headers=auth).status_code == 422
    pinned = client.post(PREVIEW, json=preview | {"brand": kit}, headers=auth)
    assert pinned.status_code == 200, pinned.text
    with Image.open(BytesIO(pinned.data)) as image:
        alpha = image.getchannel("A")
        left, top, right, bottom = alpha.getbbox()
        assert 14 <= right - left <= 20 and 14 <= bottom - top <= 20
        assert alpha.getpixel(((left + right) // 2, (top + bottom) // 2)) == 255
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM team_brand_font").fetchone()[0] == 1


def test_invalid_upload_rejected_without_creating_a_kit(station):
    client, auth, database = station
    font = font_fixture("ttf")
    for name, content, status in (
        ("probe.svg", font, 415), ("probe.otf", font, 415),
        ("probe.ttf", b"\0\1\0\0" + b"\0" * 40, 415),
        ("probe.ttf", font + bytes(FONT_BYTES), 413),
    ):
        data = upload_data(name, content, name="Rejected", style={})
        assert client.post(KITS, headers=auth, data=data).status_code == status
    data = upload_data("probe.ttf", font, name="Rejected", style={})
    assert client.post(KITS, data=data).status_code == 403
    data = upload_data("probe.ttf", font, name="Rejected", style={})
    assert client.post(KITS, headers=auth | {"Origin": "https://elsewhere.test"}, data=data).status_code == 403
    invented = {"name": "Rejected", "style": {"custom_font": hashlib.sha256(font).hexdigest()}}
    assert client.post(KITS, headers=auth, json=invented).status_code == 400
    assert client.get(KITS, headers=auth).json["kits"] == []
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM team_brand_font").fetchone()[0] == 0
