"""Focused tests for the narrow live PeerTube alternate-audio check."""

import json

import pytest

from peertube_destination import PeerTube
import peertube_multiaudio_live as live


class Response:
    def __init__(self, payload=None, headers=None, status=200):
        self._payload = payload or {}
        self.headers = headers or {}
        self.status_code = status

    def json(self):
        return self._payload


class FakeLivePeer(PeerTube):
    def __init__(self):
        self.origin = "https://peertube.example"
        self.user = {"id": 1, "videoChannels": [{"id": 7}]}
        self.calls = []
        self.uploads = 0
        self.sessions = {}
        self.videos = {}

    def call(self, method, path, **options):
        self.calls.append((method, path, options))
        headers = options.get("headers", {})
        if method == "POST" and path == "/api/v1/videos/upload-resumable":
            self.uploads += 1
            session = f"/upload/{self.uploads}"
            self.sessions[session] = dict(options.get("json", {}))
            return Response(headers={"Location": session})
        if method == "PUT" and path.startswith("/upload/"):
            metadata = self.sessions[path]
            content_range = headers.get("Content-Range", "")
            if content_range.startswith("bytes */"):
                return Response(headers={"Range": "bytes=0--1"}, status=308)
            uuid = f"video-{path.rsplit('/', 1)[1]}"
            self.videos.setdefault(
                uuid,
                {
                    "state": {"id": 1},
                    "privacy": {"id": metadata.get("privacy", 3)},
                    "name": metadata.get("name", ""),
                    "description": metadata.get("description", ""),
                },
            )
            return Response({"video": {"uuid": uuid}})
        if method == "GET" and path == "/api/v1/users/me/videos":
            return Response({"data": [], "total": 0})
        if method == "PUT" and path.startswith("/api/v1/videos/"):
            uuid = path.rsplit("/", 1)[1]
            body = options.get("json", {})
            video = self.videos[uuid]
            for key in ("name", "description"):
                if key in body:
                    video[key] = body[key]
            if "privacy" in body:
                video["privacy"]["id"] = body["privacy"]
            return Response({})
        if method == "GET" and path.startswith("/api/v1/videos/"):
            return Response(dict(self.videos[path.rsplit("/", 1)[1]]))
        raise AssertionError((method, path))


def test_live_multiaudio_check_records_warning_and_auxiliary_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("PEERTUBE_USERNAME", "root")
    monkeypatch.setenv("PEERTUBE_PASSWORD", "secret")
    created = []

    def factory(origin, username, password):
        peer = FakeLivePeer()
        created.append(peer)
        return peer

    output = tmp_path / "hosted-multiaudio.json"
    evidence = live.run(
        "https://peertube.example",
        output,
        peer_factory=factory,
        version_fetcher=lambda origin: "8.3.2",
    )

    assert len(created) == 1
    peer = created[0]
    assert peer.uploads == 3
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved == evidence
    assert evidence["real_peertube"] is True
    assert evidence["server_version"] == "8.3.2"
    assert evidence["default_publish"]["audio_warnings"] == [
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
    assert evidence["default_publish"]["auxiliary_audio"] == {}
    assert evidence["default_publish"]["privacy_id"] == 3
    auxiliary = evidence["auxiliary_publish"]
    assert auxiliary["auxiliary_video"] != auxiliary["primary_video"]
    assert auxiliary["auxiliary_privacy_id"] == 3
    assert auxiliary["primary_privacy_id"] == 3
    assert auxiliary["audio_warnings"][0]["code"] == "alternate_audio_auxiliary_video"
    assert auxiliary["audio_warnings"][0]["video"] == auxiliary["auxiliary_video"]
    assert auxiliary["auxiliary_name"].endswith("— es · Dubbed audio")
    assert auxiliary["auxiliary_audio"]["dubbed:es"]["status"] == "auxiliary_private"


def test_live_multiaudio_check_rejects_other_server_versions(tmp_path, monkeypatch):
    monkeypatch.setenv("PEERTUBE_USERNAME", "root")
    monkeypatch.setenv("PEERTUBE_PASSWORD", "secret")

    def unexpected_peer(*args):
        raise AssertionError("Peer must not be constructed for an unverified version")

    with pytest.raises(RuntimeError, match="8.3.2"):
        live.run(
            "http://localhost:19000",
            tmp_path / "hosted-multiaudio.json",
            peer_factory=unexpected_peer,
            version_fetcher=lambda origin: "8.3.1",
        )
