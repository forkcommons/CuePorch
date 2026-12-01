"""Verify that ordinary transfers retain PQ and HLG and prepare playable copies."""

from hashlib import sha256
import json
from pathlib import Path
from threading import Thread

import pytest

from cueporch import verify
from demo_source import build_server
from hdr_fixture import assert_hevc_vui, ffmpeg, hevc_hdr_options, probe_color
from vimeo_transfer import Source, migrate


@pytest.mark.parametrize(("transfer", "dolby"), [
    ("smpte2084", False), ("arib-std-b67", False), ("smpte2084", True),
], ids=["PQ", "HLG", "Dolby-P8.1"])
def test_vimeo_transfer_preserves_hdr(tmp_path, transfer, dolby):
    source = tmp_path / "vimeo" / "meeting.mp4"
    source.parent.mkdir()
    if dolby:
        fixture = Path(__file__).parent / "fixtures" / "dolby" / "profile-8-1.mp4"
        source.write_bytes(fixture.read_bytes())
    else:
        ffmpeg("-v", "error", "-filter_threads", 2, "-f", "lavfi", "-i",
               "testsrc2=s=320x180:r=6:d=1,format=yuv420p10le", *hevc_hdr_options(transfer), source)
    if dolby:
        observed = probe_color(source)
        assert {key: observed[key] for key in (
            "pix_fmt", "color_primaries", "color_space", "color_transfer",
        )} == dict(pix_fmt="yuv420p10le", color_primaries="bt2020", color_space="bt2020nc",
                   color_transfer=transfer)
    else:
        assert_hevc_vui(source, transfer)
    original = source.read_bytes()

    root = tmp_path / "library"
    with build_server(source.parent, hdr_fixture=True) as vimeo:
        worker = Thread(target=vimeo.serve_forever, daemon=True)
        worker.start()
        try:
            migrate("station", root, Source(simulation=f"http://127.0.0.1:{vimeo.server_port}"))
        finally:
            vimeo.shutdown()
            worker.join()

    verify(root)
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf8"))
    work = next(item for item in manifest["works"] if item["source_id"] == "71")
    assert work["hdr_status"] == "HDR ready"
    files = {item["role"]: item["sha256"] for item in work["files"]}
    master, sdr, hdr = (root / "objects" / files[role] for role in ("original", "sdr_playback", "hdr_playback"))
    assert master.name == sha256(original).hexdigest()
    assert master.read_bytes() == original
    assert probe_color(hdr) == dict(pix_fmt="yuv420p10le", color_primaries="bt2020",
                                    color_space="bt2020nc", color_transfer=transfer)
    assert probe_color(sdr) == dict(pix_fmt="yuv420p", color_primaries="bt709",
                                    color_space="bt709", color_transfer="bt709")
    for rendition in (master, hdr, sdr):
        ffmpeg("-v", "error", "-i", rendition, "-map", "0:v:0", "-frames:v", 2, "-f", "null", "-")
    assert ("dolby_vision_playback" in files) == dolby
    if dolby:
        viewing = root / "objects" / files["dolby_vision_playback"]
        assert viewing.name != master.name and b"private-marker" not in viewing.read_bytes()
        decoded = ffmpeg("-i", viewing, "-map", "0:V:0", "-vf", "showinfo", "-frames:v", 2,
                         "-f", "null", "-").stderr
        assert b"Dolby Vision RPU Data" in decoded and b"Dolby Vision Metadata" in decoded
