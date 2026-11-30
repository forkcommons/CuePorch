"""Prepare a single FairPlay-protected HLS rendition with an operator's packager."""

import os
from pathlib import Path
import re
from shutil import rmtree
from tempfile import TemporaryDirectory, mkdtemp
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives.serialization import Encoding

from media_tools import LOCAL_FFMPEG, run_media, video_properties
from widevine_proxy import provisioning_inputs


KEY_SYSTEM = "com.apple.fps"
MASTER = "master.m3u8"
ARTIFACT = re.compile(r"(?:master|video|audio)\.m3u8|(?:video|audio)-init\.mp4|(?:video|audio)-[0-9]{1,12}\.m4s")
CERT_LIMIT = 16 * 1024


def certificate(path):
    with Path(path).open("rb") as stream:
        value = stream.read(CERT_LIMIT + 1)
    if len(value) > CERT_LIMIT or x509.load_der_x509_certificate(value).public_bytes(Encoding.DER) != value:
        raise ValueError("Use one DER-encoded FairPlay application certificate.")
    return value


def packager_path(path):
    candidate = Path(path)
    descriptor = Path("/dev/stdin")
    if (os.name != "posix" or not (descriptor.exists() or descriptor.is_symlink()) or not candidate.is_absolute()
            or not candidate.is_file() or not os.access(candidate, os.X_OK)):
        raise ValueError("Configure an absolute Shaka Packager executable path on a POSIX host.")
    return candidate


def provisioning(payload):
    kid, key, bearer = provisioning_inputs(payload)
    return kid, key, None, bearer


def package(source, destination, stopping, packager, kid, key):
    destination.parent.mkdir(parents=True, exist_ok=True)
    encrypted = Path(mkdtemp(prefix=".protected-cipher-", dir=destination.parent))
    try:
        with TemporaryDirectory(prefix=".protected-clear-", dir=destination.parent) as temporary:
            intermediate = Path(temporary) / "source.mp4"
            encoded = run_media([
                *LOCAL_FFMPEG, "-v", "error", "-i", str(source), "-map", "0:V:0", "-map", "0:a:0?",
                "-map_metadata", "-1", "-map_chapters", "-1", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-threads", "2", "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
                "-maxrate", "8M", "-bufsize", "16M", "-sc_threshold", "0",
                "-force_key_frames", "expr:gte(t,n_forced*4)", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
                str(intermediate),
            ], stopping=stopping, timeout=14400)
            if encoded.returncode:
                raise ValueError("Unable to prepare FairPlay media.")

            def track(kind):
                return (f"in=../{intermediate.parent.name}/{intermediate.name},stream={kind},drm_label=FPS,"
                        f"init_segment={kind}-init.mp4,segment_template={kind}-$Number$.m4s,playlist_name={kind}.m3u8")

            arguments = [track("video")]
            audio = video_properties(intermediate).get("audio")
            if audio:
                arguments.append(track("audio") + ",hls_group_id=audio,hls_name=Primary")
            uri = "skd://" + str(UUID(bytes=kid))
            # Abseil reads this flag file from a private stdin pipe. The key
            # never appears in the process arguments, a flag file, or a log.
            flags = f"--enable_raw_key_encryption\n--keys=label=FPS:key_id={kid.hex()}:key={key.hex()}\n"
            result = run_media([
                str(packager), "--flagfile=/dev/stdin", *arguments, "--protection_systems=FairPlay",
                "--protection_scheme=cbcs", "--clear_lead=0", "--segment_duration=4",
                f"--hls_key_uri={uri}", f"--hls_master_playlist_output={MASTER}",
            ], stopping=stopping, timeout=14400, cwd=encrypted, input_bytes=flags.encode("ascii"))
            if result.returncode:
                raise ValueError("Unable to package FairPlay media.")
            validate(encrypted, uri, bool(audio))
        encrypted.rename(destination)
    except BaseException:
        rmtree(encrypted)
        raise


def validate(directory, uri, audio):
    items = list(directory.iterdir())
    if any(item.is_symlink() or not item.is_file() or not ARTIFACT.fullmatch(item.name) for item in items):
        raise ValueError("Unexpected FairPlay output files.")
    files = {item.name for item in items}
    master = (directory / MASTER).read_text(encoding="utf-8")
    if ([line for line in master.splitlines() if line and not line.startswith("#")] != ["video.m3u8"]
            or re.findall(r'\bURI="([^"]*)"', master) != (["audio.m3u8"] if audio else [])):
        raise ValueError("FairPlay master playlist is incomplete.")
    for track in ("video", "audio") if audio else ("video",):
        playlist = (directory / f"{track}.m3u8").read_text(encoding="utf-8")
        lines = playlist.splitlines()
        keys = [line for line in lines if line.startswith("#EXT-X-KEY:")]
        names = [line for line in lines if line and not line.startswith("#")]
        expected_key = {"METHOD=SAMPLE-AES", f'URI="{uri}"', 'KEYFORMAT="com.apple.streamingkeydelivery"',
                        'KEYFORMATVERSIONS="1"'}
        if (len(keys) != 1 or set(keys[0].removeprefix("#EXT-X-KEY:").split(",")) != expected_key
                or "#EXT-X-ENDLIST" not in lines or not names or lines.index(keys[0]) > lines.index(names[0])
                or re.findall(r'\bURI="([^"]*)"', playlist) != [f"{track}-init.mp4", uri]
                or any(name not in files or not name.startswith(track + "-") or not name.endswith(".m4s") for name in names)):
            raise ValueError("FairPlay media playlist is incomplete.")
        initial = directory / f"{track}-init.mp4"
        if not initial.is_file() or b"schm\0\0\0\0cbcs" not in initial.read_bytes():
            raise ValueError("FairPlay initialization lacks CBCS protection.")
