from pathlib import Path
import hashlib
import json
import zipfile
from installed_versions import generate_replacement

def synthetic_station_package(root: Path) -> Path:
    package = root / "cable.zip"
    media = generate_replacement(root / "station.mp4", width=256, seconds=2).read_bytes()
    captions = b"WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nStation review fixture\n"
    manifest = {"profile": "civiccast-cable-file-package-v1", "asset_id": "station-review", "title": "Station review"}
    with zipfile.ZipFile(package, "w") as archive:
        for name, path, data in (("media", "media/episode.mp4", media), ("captions", "captions/episode.vtt", captions)):
            archive.writestr(path, data)
            manifest[name] = dict(path=path, sha256=hashlib.sha256(data).hexdigest(), bytes=len(data))
        archive.writestr("manifest.json", json.dumps(manifest))
    return package
