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
