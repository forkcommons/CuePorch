"""Alternate audio disposition on PeerTube publication."""

import json

from catalog import video_version_key
from peertube_destination import PeerTube


class Response:
    def __init__(self, payload=None, headers=None, status=200):
        self._payload = payload or {}
        self.headers = headers or {}
        self.status_code = status

    def json(self):
        return self._payload


class FakePeer(PeerTube):
    def __init__(self):
        self.origin = "https://peertube.example"
        self.user = {"id": 1, "videoChannels": [{"id": 7}]}
        self.calls = []
        self.uploads = 0

    def call(self, method, path, **options):
        self.calls.append((method, path, options))
        if method == "POST" and path == "/api/v1/videos/upload-resumable":
            self.uploads += 1
            return Response(headers={"Location": f"/upload/{self.uploads}"})
        if method == "PUT" and path.startswith("/upload/"):
            if options.get("headers", {}).get("Content-Range", "").startswith("bytes */"):
                name = path.rsplit("/", 1)[1]
                return Response({"video": {"uuid": f"video-{name}"}})
        if method == "GET" and path == "/api/v1/users/me/videos":
            return Response({"data": [], "total": 0})
        if method == "GET" and path.startswith("/api/v1/videos/"):
            return Response({"state": {"id": 1}})
        if method in ("PUT", "DELETE") and path.startswith("/api/v1/videos/"):
            return Response({})
        raise AssertionError((method, path))


def make_work(root, *, audio=True):
    main_sha, track_sha = "a" * 64, "b" * 64
    (root / "objects").mkdir(exist_ok=True)
    (root / "objects" / main_sha).write_bytes(b"v" * 10)
    (root / "objects" / track_sha).write_bytes(b"d" * 20)
    work = {
        "id": "w1",
        "title": "Demo",
        "description": "A video",
        "files": [{"role": "playback", "sha256": main_sha, "bytes": 10, "format": "mp4"}],
        "source_privacy": "anybody",
        "source_embed_policy": "anywhere",
    }
    if audio:
        key = video_version_key(work)
        work["language_edits"] = {
            key: {
                "audio": [
                    {
                        "language": "es",
                        "kind": "dubbed",
                        "source": {"sha256": "c" * 64, "bytes": 5, "format": "mp3"},
                        "rendition": {"sha256": track_sha, "bytes": 20, "format": "mp4"},
                    }
                ]
            }
        }
    return work


def test_default_receipt_records_structured_alternate_audio_warning(tmp_path):
    work = make_work(tmp_path)
    receipt = tmp_path / "receipt.json"
    peer = FakePeer()
    assert peer.publish(tmp_path, work, receipt, public=False) == "video-1"
    state = json.loads(receipt.read_text())
    assert state["warnings"] == [
        "Alternate audio is retained in the Library for CuePorch-managed playback. "
        "This destination accepts only the primary audio for this video."
    ]
    assert state["audio_warnings"] == [
        {
            "code": "alternate_audio_unsupported",
            "language": "es",
            "kind": "dubbed",
            "message": (
                "PeerTube has no native alternate audio track selection; "
                "es dubbed audio was not published."
            ),
        }
    ]
    assert peer.uploads == 1
    assert "auxiliary_audio" not in state


def test_auxiliary_audio_option_publishes_and_reuses_a_separate_video(tmp_path):
    work = make_work(tmp_path)
    receipt = tmp_path / "receipt.json"
    peer = FakePeer()
    assert (
        peer.publish(tmp_path, work, receipt, public=False, auxiliary_audio=True)
        == "video-1"
    )
    state = json.loads(receipt.read_text())
    assert peer.uploads == 2
    entry = state["auxiliary_audio"]["dubbed:es"]
    assert entry["video"] == "video-2"
    assert entry["status"] == "auxiliary_private"
    assert state["warnings"] == [
        "PeerTube has no native alternate audio track selection. "
        "Alternate audio tracks were published as separate auxiliary videos."
    ]
    assert state["audio_warnings"][0]["code"] == "alternate_audio_auxiliary_video"
    assert state["audio_warnings"][0]["video"] == "video-2"
    assert not any(
        method == "PUT" and path == "/api/v1/videos/video-2"
        and options.get("json", {}).get("privacy") == 1
        for method, path, options in peer.calls
    )

    peer.calls.clear()
    assert (
        peer.publish(tmp_path, work, receipt, public=False, auxiliary_audio=True)
        == "video-1"
    )
    assert peer.uploads == 2
    state = json.loads(receipt.read_text())
    assert state["auxiliary_audio"]["dubbed:es"]["video"] == "video-2"
    assert any(
        method == "PUT" and path == "/api/v1/videos/video-2"
        and "name" in options.get("json", {})
        for method, path, options in peer.calls
    )


def test_auxiliary_audio_is_removed_from_destination_when_track_is_deleted(tmp_path):
    work = make_work(tmp_path)
    receipt = tmp_path / "receipt.json"
    peer = FakePeer()
    peer.publish(tmp_path, work, receipt, public=False, auxiliary_audio=True)
    work = make_work(tmp_path, audio=False)
    peer.calls.clear()
    peer.publish(tmp_path, work, receipt, public=False, auxiliary_audio=True)
    state = json.loads(receipt.read_text())
    assert "auxiliary_audio" not in state
    assert ("DELETE", "/api/v1/videos/video-2", {}) in [
        (m, p, {}) for m, p, _ in peer.calls if m == "DELETE"
    ]
