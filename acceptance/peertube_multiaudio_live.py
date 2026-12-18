"""Narrow live PeerTube v8.3.2 alternate-audio verification.

Runs against the disposable loopback PeerTube host provisioned by
acceptance/ci-host.sh on a hosted Linux runner (deploy/compose.yml pins
chocobozzz/peertube:v8.3.2). It checks the server version, publishes one tiny
work through the default warning path and one through the optional auxiliary
video fallback, and records the observed destination state.

This check verifies alternate-audio disposition only. It is not a full live
station pilot and does not claim live third-party tenant or public-DNS proof.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from uuid import uuid4

import requests

from catalog import video_version_key
from peertube_destination import PeerTube

EXPECTED_SERVER_VERSION = "8.3.2"


def server_version(origin):
    response = requests.get(
        origin.rstrip("/") + "/api/v1/config", timeout=30, allow_redirects=False
    )
    response.raise_for_status()
    return response.json().get("serverVersion")


def ffmpeg_binary():
    configured = os.environ.get("CUEPORCH_FFMPEG") or shutil.which("ffmpeg")
    if configured:
        return configured
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def synthesize(path, frequency):
    subprocess.run(
        [
            ffmpeg_binary(),
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=navy:s=320x180:r=15:d=2",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency={frequency}:duration=2",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
    )


def object_info(path, format_name):
    return {
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "bytes": path.stat().st_size,
        "format": format_name,
    }


def build_collection(root, work_id, title):
    main_video = root / "main.mp4"
    alternate_video = root / "alternate.mp4"
    synthesize(main_video, 440)
    synthesize(alternate_video, 880)
    objects = root / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    main_info = object_info(main_video, "mp4")
    alternate_info = object_info(alternate_video, "mp4")
    for source, info in ((main_video, main_info), (alternate_video, alternate_info)):
        target = objects / info["sha256"]
        if not target.exists():
            shutil.copyfile(source, target)
    work = {
        "id": work_id,
        "title": title,
        "description": "Disposable live PeerTube alternate-audio verification.",
        "files": [
            {
                "role": "playback",
                "sha256": main_info["sha256"],
                "bytes": main_info["bytes"],
                "format": "mp4",
            }
        ],
        "source_privacy": "anybody",
        "source_embed_policy": "anywhere",
    }
    work["language_edits"] = {
        video_version_key(work): {
            "audio": [
                {
                    "language": "es",
                    "kind": "dubbed",
                    "source": alternate_info,
                    "rendition": alternate_info,
                }
            ]
        }
    }
    return work


def video_detail(peer, video_uuid):
    return peer.call("GET", "/api/v1/videos/" + video_uuid).json()


def run(
    origin,
    output,
    *,
    peer_factory=PeerTube,
    version_fetcher=server_version,
):
    origin = origin.rstrip("/")
    version = version_fetcher(origin)
    if not isinstance(version, str) or not version.startswith(EXPECTED_SERVER_VERSION):
        raise RuntimeError(
            f"Expected pinned PeerTube {EXPECTED_SERVER_VERSION}, observed {version!r}"
        )
    username = os.environ["PEERTUBE_USERNAME"]
    password = os.environ["PEERTUBE_PASSWORD"]
    suffix = uuid4().hex[:12]
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        peer = peer_factory(origin, username, password)

        default_work = build_collection(
            root,
            f"multiaudio-default-{suffix}",
            f"CuePorch alternate audio warning check {suffix}",
        )
        default_receipt = root / "default-receipt.json"
        default_primary = peer.publish(
            root, default_work, default_receipt, public=False
        )
        default_state = json.loads(default_receipt.read_text(encoding="utf-8"))
        if default_state["video"] != default_primary:
            raise AssertionError("Default publish receipt video identity mismatch")
        if default_state["visibility"] != "private":
            raise AssertionError("Default publish work must remain private")
        if default_state.get("auxiliary_audio"):
            raise AssertionError("Default publish uploaded an auxiliary video")
        if [item["code"] for item in default_state["audio_warnings"]] != [
            "alternate_audio_unsupported"
        ]:
            raise AssertionError(
                "Default publish did not record the structured alternate-audio warning"
            )
        default_detail = video_detail(peer, default_primary)
        if default_detail["state"]["id"] != 1 or default_detail["privacy"]["id"] != 3:
            raise AssertionError("Default published video is not private and processed")

        auxiliary_work = build_collection(
            root,
            f"multiaudio-auxiliary-{suffix}",
            f"CuePorch alternate audio auxiliary check {suffix}",
        )
        auxiliary_receipt = root / "auxiliary-receipt.json"
        auxiliary_primary = peer.publish(
            root,
            auxiliary_work,
            auxiliary_receipt,
            public=False,
            auxiliary_audio=True,
        )
        auxiliary_state = json.loads(auxiliary_receipt.read_text(encoding="utf-8"))
        entry = auxiliary_state["auxiliary_audio"]["dubbed:es"]
        auxiliary_uuid = entry["video"]
        if auxiliary_uuid == auxiliary_primary:
            raise AssertionError("Auxiliary audio reused the primary video identity")
        if entry["status"] != "auxiliary_private":
            raise AssertionError("Auxiliary audio video is not recorded private")
        if auxiliary_state["audio_warnings"][0]["code"] != "alternate_audio_auxiliary_video":
            raise AssertionError(
                "Auxiliary publish did not record the separate-video warning"
            )
        if auxiliary_state["audio_warnings"][0]["video"] != auxiliary_uuid:
            raise AssertionError("Auxiliary warning does not identify the uploaded video")
        primary_detail = video_detail(peer, auxiliary_primary)
        auxiliary_detail = video_detail(peer, auxiliary_uuid)
        expected_label = "es · Dubbed audio"
        expected_name = (
            f"{auxiliary_work['title'][:100]} — {expected_label}"[:120]
        )
        if auxiliary_detail["name"] != expected_name:
            raise AssertionError("Auxiliary video metadata was not applied")
        if "Alternate audio track: " + expected_label not in auxiliary_detail.get(
            "description", ""
        ):
            raise AssertionError("Auxiliary video description was not applied")
        if (
            primary_detail["state"]["id"] != 1
            or primary_detail["privacy"]["id"] != 3
            or auxiliary_detail["state"]["id"] != 1
            or auxiliary_detail["privacy"]["id"] != 3
        ):
            raise AssertionError(
                "Auxiliary publish left a video private but unprocessed or public"
            )

        evidence = {
            "real_peertube": True,
            "server_version": version,
            "origin": origin,
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "run_suffix": suffix,
            "default_publish": {
                "video": default_primary,
                "visibility": default_state["visibility"],
                "server_state_id": default_detail["state"]["id"],
                "privacy_id": default_detail["privacy"]["id"],
                "warnings": default_state["warnings"],
                "audio_warnings": default_state["audio_warnings"],
                "auxiliary_audio": default_state.get("auxiliary_audio", {}),
            },
            "auxiliary_publish": {
                "primary_video": auxiliary_primary,
                "primary_server_state_id": primary_detail["state"]["id"],
                "primary_privacy_id": primary_detail["privacy"]["id"],
                "auxiliary_video": auxiliary_uuid,
                "auxiliary_name": auxiliary_detail["name"],
                "auxiliary_server_state_id": auxiliary_detail["state"]["id"],
                "auxiliary_privacy_id": auxiliary_detail["privacy"]["id"],
                "visibility": auxiliary_state["visibility"],
                "warnings": auxiliary_state["warnings"],
                "audio_warnings": auxiliary_state["audio_warnings"],
                "auxiliary_audio": auxiliary_state["auxiliary_audio"],
            },
            "boundary": (
                "Loopback disposable PeerTube "
                + EXPECTED_SERVER_VERSION
                + " provisioned by deploy/compose.yml; verifies alternate-audio "
                "warning and auxiliary-video disposition only, not public exposure, "
                "third-party tenants, or a full live station pilot."
            ),
        }
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", help="Loopback PeerTube origin, e.g. http://localhost:19000")
    parser.add_argument("output", type=Path, help="Evidence JSON output path")
    args = parser.parse_args()
    evidence = run(args.origin, args.output)
    print(
        "PeerTube "
        + evidence["server_version"]
        + " alternate-audio warning + auxiliary upload verified ("
        + evidence["run_suffix"]
        + ")"
    )


if __name__ == "__main__":
    main()
