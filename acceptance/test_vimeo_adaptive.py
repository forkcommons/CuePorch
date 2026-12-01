"""Exercise download-authorized adaptive transfer through the Vimeo API."""
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import urlsplit

from cueporch import checksum
from media_tools import LOCAL_FFMPEG, run_media
from test_drive_import import service_worker
from vimeo_transfer import Source, migrate


def test_download_authorized_hls_transfers_privately_and_resumes(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    for name, capture, codec in (
        ("picture", "testsrc2=s=320x180:r=10:d=2", ["-c:v", "libx264", "-threads", "1", "-g", "10"]),
        ("sound", "sine=frequency=440:duration=2", ["-c:a", "aac"]),
    ):
        generated = run_media([*LOCAL_FFMPEG, "-v", "error", "-f", "lavfi", "-i", capture, *codec,
                               "-f", "hls", "-hls_time", "1", "-hls_segment_type", "fmp4", "-hls_playlist_type", "vod",
                               "-hls_fmp4_init_filename", name + "-init.mp4", name + ".m3u8"], cwd=media)
        assert generated.returncode == 0, generated.stderr
    (media / "master.m3u8").write_text(
        '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="default",NAME="Original",DEFAULT=YES,URI="sound.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=400000,RESOLUTION=320x180,AUDIO="default"\npicture.m3u8\n',
        encoding="utf8",
    )
    requests, unavailable = Counter(), {"/hls/picture0.m4s"}

    class API(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            requests[path] += 1
            if path.startswith("/hls/"):
                assert "Authorization" not in self.headers
                if path in unavailable:
                    return self.send_error(403)
                if path == "/hls/foreign.m3u8":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/never")
                    self.end_headers()
                    return
                if path == "/hls/locked.m3u8":
                    data = b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key-never-read"\n#EXT-X-ENDLIST\n'
                else:
                    data = (media / path.rsplit("/", 1)[-1]).read_bytes()
            else:
                assert self.headers["Authorization"] == "Bearer cueporch-fixture"
                if path == "/me":
                    value = dict(uri="/users/10")
                elif path == "/me/videos":
                    value = [dict(uri=f"/videos/{number}", name=f"Work {number}", modified_time="test",
                                  privacy=dict(view="nobody", download=allowed),
                                  play=dict(hls=dict(link=f"http://127.0.0.1:{self.server.server_port}/hls/{item}.m3u8")))
                             for number, allowed, item in ((1, True, "master"), (2, False, "never"),
                                                           (3, True, "foreign"), (4, True, "locked"))]
                else:
                    value = []
                data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    root = tmp_path / "transfer"
    with ThreadingHTTPServer(("127.0.0.1", 0), API) as server, service_worker(server):
        source = Source(f"http://127.0.0.1:{server.server_port}")
        migrate("station", root, source, dry_run=True)
        preview = json.loads((root / "inventory.json").read_text())["works"]
        assert [work["disposition"] for work in preview[:2]] == ["playback available", "owner file needed"]
        assert not any(path.startswith("/hls/") for path in requests)

        migrate("station", root, source, captioner=lambda *_: None)
        assert not (root / "checkpoints" / "1.json").exists()
        unavailable.clear()
        migrate("station", root, source, captioner=lambda *_: None)
        first, forbidden, foreign, locked = json.loads((root / "manifest.json").read_text())["works"]
        assert (first["publication"], first["disposition"]) == ("private", "playback copy only")
        assert [item["role"] for item in first["files"]] == ["playback"]
        assert forbidden["disposition"] == "owner file needed"
        assert foreign["transfer_issues"] == [{"role": "playback", "reason": "unexpected_adaptive_media_origin"}]
        assert locked["transfer_issues"] == [{"role": "playback", "reason": "unsupported_adaptive_playlist"}]
        assert requests["/hls/picture1.m4s"] == 1
        assert requests["/hls/never.m3u8"] == requests["/hls/key-never-read"] == 0
        stored = root / "objects" / first["files"][0]["sha256"]
        assert checksum(stored) == stored.name
        decoded = run_media([*LOCAL_FFMPEG, "-v", "error", "-i", str(stored),
                             "-map", "0:v:0", "-map", "0:a:0", "-f", "null", "-"])
        assert decoded.returncode == 0, decoded.stderr
        count = requests["/hls/picture0.m4s"]
        migrate("station", root, source, captioner=lambda *_: None)
        assert requests["/hls/picture0.m4s"] == count

def test_download_authorized_dash_keeps_audio_groups_and_confines_origins(tmp_path):
    from xml.etree import ElementTree as XML

    media = tmp_path / "dash"
    media.mkdir()
    generated = run_media([
        *LOCAL_FFMPEG, "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=s=160x90:r=10:d=2",
        "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10:d=2",
        "-f", "lavfi", "-i", "color=blue:s=128x72:r=10:d=2",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
        "-map", "0:v", "-map", "1:v", "-map", "2:v", "-map", "3:a", "-map", "4:a",
        "-c:v", "libx264", "-threads", "1", "-g", "10", "-keyint_min", "10", "-sc_threshold", "0",
        "-b:v:0", "100k", "-b:v:1", "300k", "-c:a", "aac", "-b:a", "48k",
        "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=spa",
        "-f", "dash", "-seg_duration", "1", "-adaptation_sets", "id=0,streams=0,1 id=1,streams=2 id=2,streams=3 id=3,streams=4",
        "manifest.mpd",
    ], cwd=media)
    assert generated.returncode == 0, generated.stderr
    manifest = (media / "manifest.mpd").read_bytes()
    namespace = "{urn:mpeg:dash:schema:mpd:2011}"
    tree = XML.fromstring(manifest)
    encrypted = XML.fromstring(manifest)
    XML.SubElement(encrypted.find(".//" + namespace + "AdaptationSet"), namespace + "ContentProtection",
                   schemeIdUri="urn:mpeg:dash:mp4protection:2011", value="cenc")
    foreign = XML.fromstring(manifest)
    XML.SubElement(foreign, namespace + "BaseURL").text = "http://127.0.0.1:1/foreign/"
    protected_header = XML.fromstring(manifest)
    selected = protected_header.find(".//" + namespace + "Representation[@id='1']")
    selected.find(namespace + "SegmentTemplate").set("initialization", "protected-init.m4s")
    selected.find(namespace + "SegmentTemplate").set("media", "never-segment-$Number$.m4s")
    header = (media / "init-stream1.m4s").read_bytes()
    (media / "protected-init.m4s").write_bytes(header + b"\x00\x00\x00\x20pssh" + bytes(24))
    dynamic = XML.fromstring(manifest)
    dynamic.set("type", "dynamic")
    invalid = b'<!DOCTYPE MPD [<!ENTITY example "not allowed">]>' + manifest.split(b"\n", 1)[1]
    requests, unavailable = Counter(), {"/dash/chunk-stream1-00001.m4s"}

    class API(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            requests[path] += 1
            if path.startswith("/dash/"):
                assert "Authorization" not in self.headers
                if path in unavailable:
                    return self.send_error(403)
                name = path.rsplit("/", 1)[-1]
                if name == "redirect.mpd":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/other")
                    self.end_headers()
                    return
                variants = {"encrypted.mpd": XML.tostring(encrypted), "foreign.mpd": XML.tostring(foreign),
                            "dynamic.mpd": XML.tostring(dynamic), "invalid.mpd": invalid,
                            "header.mpd": XML.tostring(protected_header)}
                data = variants[name] if name in variants else (media / name).read_bytes()
            else:
                assert self.headers["Authorization"] == "Bearer cueporch-fixture"
                if path == "/me":
                    value = dict(uri="/users/10")
                elif path == "/me/videos":
                    value = [dict(uri=f"/videos/{number}", name=f"Work {number}", modified_time="static",
                                  privacy=dict(view="nobody", download=allowed),
                                  play=dict(dash=dict(link=f"http://127.0.0.1:{self.server.server_port}/dash/{name}.mpd")))
                             for number, allowed, name in (
                                 (1, True, "manifest"), (2, False, "never"), (3, True, "encrypted"),
                                 (4, True, "foreign"), (5, True, "dynamic"), (6, True, "redirect"),
                                 (7, True, "invalid"), (8, True, "header"),
                             )]
                else:
                    value = []
                data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    assert len(tree.findall(".//" + namespace + "AdaptationSet")) == 4
    root = tmp_path / "transfer"
    with ThreadingHTTPServer(("127.0.0.1", 0), API) as server, service_worker(server):
        source = Source(f"http://127.0.0.1:{server.server_port}")
        migrate("station", root, source, dry_run=True)
        assert not any(path.startswith("/dash/") for path in requests)
        migrate("station", root, source, captioner=lambda *_: None)
        assert not (root / "checkpoints" / "1.json").exists()
        unavailable.clear()
        migrate("station", root, source, captioner=lambda *_: None)
        first, forbidden, *denied = json.loads((root / "manifest.json").read_text())["works"]
        assert (first["publication"], first["disposition"]) == ("private", "playback copy only")
        assert [(item["role"], item["provenance"]) for item in first["files"]] == [("playback", "Vimeo DASH")]
        assert forbidden["disposition"] == "owner file needed"
        assert [work["transfer_issues"][0]["reason"] for work in denied] == [
            "unsupported_dash_manifest", "unexpected_adaptive_media_origin", "adaptive_recording_not_complete",
            "unexpected_adaptive_media_origin", "unsupported_dash_manifest", "unsupported_adaptive_playlist",
        ]
        assert requests["/dash/never.mpd"] == requests["/dash/init-stream0.m4s"] == 0
        assert requests["/dash/chunk-stream1-00002.m4s"] == 1
        assert requests["/dash/protected-init.m4s"] == 2
        assert not any("never-segment" in path for path in requests)
        stored = root / "objects" / first["files"][0]["sha256"]
        assert checksum(stored) == stored.name
        details = run_media(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(stored)])
        assert details.returncode == 0, details.stderr
        video, angle, first_audio, second_audio = json.loads(details.stdout)["streams"]
        assert [video["width"], angle["width"]] == [320, 128]
        assert [item["tags"]["language"] for item in (first_audio, second_audio)] == ["eng", "spa"]
        decoded = run_media([*LOCAL_FFMPEG, "-v", "error", "-xerror", "-i", str(stored), "-map", "0:v",
                             "-map", "0:a:0", "-map", "0:a:1", "-f", "null", "-"])
        assert decoded.returncode == 0, decoded.stderr
        count = requests["/dash/chunk-stream1-00002.m4s"]
        migrate("station", root, source, captioner=lambda *_: None)
        assert requests["/dash/chunk-stream1-00002.m4s"] == count
