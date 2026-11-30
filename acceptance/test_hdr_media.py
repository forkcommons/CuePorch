"""Verify that a 4K HDR master survives upload and portable export."""

from contextlib import ExitStack
from hashlib import sha256
import json
import secrets

from export_institution import export
from institution import create_app
from media_tools import LOCAL_FFMPEG, prepare_screening, run_media, video_properties


def ffmpeg(*options):
    result = run_media([*LOCAL_FFMPEG, "-hide_banner", *map(str, options)], timeout=60)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    return result


def test_4k_hdr_master_and_sdr_screening(tmp_path, monkeypatch):
    source = tmp_path / "hdr10.mp4"
    # One UHD frame with four flat PQ luminance steps. The small file still
    # exercises actual UHD decoding, the color transform and chroma subsampling.
    fixture = (
        "nullsrc=s=3840x2160:r=1,format=yuv420p10le,"
        "geq=lum='if(lt(X,W/4),64,if(lt(X,W/2),350,if(lt(X,W*3/4),550,710)))':cb=512:cr=512"
    )
    mastering = "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"
    ffmpeg("-loglevel", "error", "-filter_threads", 2, "-f", "lavfi", "-i", fixture, "-frames:v", 1,
           "-c:v", "libx265", "-preset", "ultrafast", "-tag:v", "hvc1", "-color_range", "tv",
           "-colorspace", "bt2020nc", "-color_primaries", "bt2020", "-color_trc", "smpte2084",
           "-x265-params", "pools=none:frame-threads=2:hdr10=1:colorprim=bt2020:transfer=smpte2084:"
           f"colormatrix=bt2020nc:master-display={mastering}:max-cll=1000,400", source)
    digest = sha256(source.read_bytes()).hexdigest()

    monkeypatch.setenv("CUEPORCH_PUBLIC_URL", "")
    monkeypatch.setattr("institution.library_worker.start", lambda *args, **kwargs: None)
    root = tmp_path / "library"
    (root / "objects").mkdir(parents=True)
    (root / "manifest.json").write_text('{"institution":"station","schema":1,"works":[]}', encoding="utf-8")
    database = tmp_path / "workspace.sqlite"
    operator = secrets.token_urlsafe(32)
    auth = {"Authorization": "Bearer " + operator, "X-CuePorch-Team": "1"}
    with ExitStack() as stack:
        app = create_app(root, database, operator, "station")
        for name, stop in app.extensions.items():
            if name.startswith("stop_") and callable(stop):
                stack.callback(stop)
        client = app.test_client()
        with source.open("rb") as stream:
            response = client.post("/api/library/uploads", headers=auth, data={
                "file": (stream, source.name), "upload_id": secrets.token_hex(16),
            }, content_type="multipart/form-data")
        assert response.status_code == 201, response.get_data(as_text=True)
        work = response.get_json()["id"]
        prefix = "/api/library/work/" + work
        link = client.post(prefix + "/review-links", headers=auth, json={"name": "HDR review"})
        assert link.status_code == 201
        review = client.get(link.get_json()["path"]).get_data(as_text=True)
        assert "Screening copy · SDR (BT.709) · 1280 × 720" in review
        assert "Original · HDR (PQ) · 3840 × 2160" in review
        details = client.get(prefix + "/details", headers=auth).get_json()
        assert details["media"]["dynamic_range"] == "HDR (PQ)"
        assert details["playback_dynamic_range"] == "SDR (BT.709)"

        portable = tmp_path / "portable"
        export(root, database, portable)

    collection = portable / "collection"
    item = json.loads((collection / "manifest.json").read_text(encoding="utf-8"))["works"][0]
    files = {file["role"]: file["sha256"] for file in item["files"]}
    assert files["original"] == digest
    master, screening = (collection / "objects" / files[role] for role in ("original", "playback"))
    assert sha256(master.read_bytes()).hexdigest() == digest
    original = ffmpeg("-i", master, "-vf", "showinfo", "-frames:v", 1, "-f", "null", "-").stderr
    assert b"yuv420p10le" in original and b"3840x2160" in original and b"smpte2084" in original
    assert b"mastering display" in original.lower() and b"maxcll=1000, maxfall=400" in original.lower()

    converted = ffmpeg("-i", screening, "-vf", "showinfo", "-frames:v", 1, "-f", "rawvideo", "-pix_fmt", "gray", "-")
    assert b"yuv420p(tv, bt709" in converted.stderr and b"1280x720" in converted.stderr
    assert b"mastering display" not in converted.stderr.lower() and b"content light level" not in converted.stderr.lower()
    row = 360 * 1280
    black, shadow, highlight, peak = [converted.stdout[row + x] for x in (160, 480, 800, 1120)]
    assert black < 9 and 20 < shadow < 110 and 125 < highlight < peak < 253, (black, shadow, highlight, peak)


def test_hlg_screening_uses_sdr_color(tmp_path):
    source, output = tmp_path / "hlg.mp4", tmp_path / "screening.mp4"
    ffmpeg("-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=1",
           "-frames:v", 1, "-c:v", "libx264", "-threads", 2, "-pix_fmt", "yuv420p10le",
           "-vf", "setparams=range=limited:color_primaries=bt2020:color_trc=arib-std-b67:colorspace=bt2020nc",
           source)
    assert video_properties(source)["dynamic_range"] == "HDR (HLG)"
    prepare_screening(source, output)
    assert video_properties(output)["dynamic_range"] == "SDR (BT.709)"
