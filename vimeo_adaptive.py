"""Stage explicitly authorized Vimeo HLS VOD as a local playback copy."""

import re
import subprocess
from urllib.parse import urljoin

from cueporch import checksum
from media_tools import LOCAL_FFMPEG, run_media


MAX_PLAYLIST = 4 * 1024**2
MAX_SEGMENT = 128 * 1024**2
MAX_RECORDING = 32 * 1024**3
MAX_SEGMENTS = 20000
ATTRIBUTES = re.compile(r'(?:^|,)([A-Z0-9-]+)=("[^"]*"|[^,]*)')


class AdaptiveFailure(ValueError):
    pass


def link(video):
    # Playback-only URLs alone do not establish permission to retain a copy.
    if (video.get("privacy") or {}).get("download") is not True:
        return None
    hls = (video.get("play") or {}).get("hls")
    return hls["link"] if isinstance(hls, dict) and isinstance(hls.get("link"), str) and hls["link"] else None


def attributes(line):
    return {key: value.strip('"') for key, value in ATTRIBUTES.findall(line.split(":", 1)[1])}


def playlist(fetch, url):
    with fetch(url) as response:
        raw = response.read(MAX_PLAYLIST + 1)
        origin = response.geturl()
    if len(raw) > MAX_PLAYLIST:
        raise AdaptiveFailure("adaptive_playlist_too_large")
    try:
        lines = [line.strip() for line in raw.decode("utf-8-sig").splitlines() if line.strip()]
    except UnicodeDecodeError:
        raise AdaptiveFailure("invalid_adaptive_playlist") from None
    if not lines or lines[0] != "#EXTM3U":
        raise AdaptiveFailure("invalid_adaptive_playlist")
    if any(line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:", "#EXT-X-BYTERANGE:",
                            "#EXT-X-DISCONTINUITY", "#EXT-X-DEFINE:")) for line in lines):
        raise AdaptiveFailure("unsupported_adaptive_playlist")
    return origin, lines


def rendition(fetch, url):
    base, lines = playlist(fetch, url)
    streams = []
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            entry = attributes(line)
            if index + 1 == len(lines) or lines[index + 1].startswith("#"):
                raise AdaptiveFailure("invalid_adaptive_playlist")
            streams.append((entry, lines[index + 1]))
    if not streams:
        return (base, lines), None

    def quality(stream):
        item, _ = stream
        height = item.get("RESOLUTION", "").partition("x")[2]
        rate = item.get("BANDWIDTH", "")
        return int(height) if height.isdigit() else 0, int(rate) if rate.isdigit() else 0

    best, child = max(streams, key=quality)
    audio = None
    if best.get("AUDIO"):
        group = [attributes(line) for line in lines if line.startswith("#EXT-X-MEDIA:")]
        group = [track for track in group if track.get("TYPE") == "AUDIO" and track.get("GROUP-ID") == best["AUDIO"]]
        if not group:
            raise AdaptiveFailure("invalid_adaptive_playlist")
        selected = max(group, key=lambda track: track.get("DEFAULT") == "YES")
        if selected.get("URI"):
            audio = playlist(fetch, urljoin(base, selected["URI"]))
    return playlist(fetch, urljoin(base, child)), audio


def stage_track(fetch, manifest, path, capacity, remaining):
    base, lines = manifest
    segments, init, awaiting = [], None, False
    if lines[-1] != "#EXT-X-ENDLIST":
        raise AdaptiveFailure("adaptive_recording_not_complete")
    for line in lines[1:]:
        if line.startswith("#EXT-X-MAP:"):
            entry = attributes(line)
            if init or segments or not entry.get("URI") or "BYTERANGE" in entry:
                raise AdaptiveFailure("unsupported_adaptive_playlist")
            init = entry["URI"]
        elif line.startswith("#EXTINF:") and not awaiting:
            awaiting = True
        elif not line.startswith("#"):
            if not awaiting:
                raise AdaptiveFailure("invalid_adaptive_playlist")
            segments.append(line)
            awaiting = False
    if not segments or awaiting or len(segments) > MAX_SEGMENTS:
        raise AdaptiveFailure("invalid_adaptive_playlist")
    with path.open("wb") as output:
        for segment in ([init] if init else []) + segments:
            with fetch(urljoin(base, segment)) as response:
                announced = response.headers.get("Content-Length")
                if announced is not None and (not announced.isdigit() or int(announced) > min(MAX_SEGMENT, remaining)):
                    raise AdaptiveFailure("adaptive_recording_too_large")
                capacity(int(announced) if announced else min(MAX_SEGMENT, remaining))
                received = 0
                while block := response.read(1024 * 1024):
                    received += len(block)
                    remaining -= len(block)
                    if received > MAX_SEGMENT or remaining < 0:
                        raise AdaptiveFailure("adaptive_recording_too_large")
                    output.write(block)
                if not received or (announced is not None and received != int(announced)):
                    raise AdaptiveFailure("incomplete_media")
    return ["-f", "mov" if init else "mpegts", "-i", str(path)], remaining


def store(root, temporary, fetch, url, capacity):
    video, audio = rendition(fetch, url)
    options, left = stage_track(fetch, video, temporary / "video", capacity, MAX_RECORDING)
    if audio:
        audio_options, left = stage_track(fetch, audio, temporary / "audio", capacity, left)
        options.extend(audio_options)
    capacity(MAX_RECORDING - left)
    target = temporary / "playback.mp4"
    try:
        result = run_media([
            *LOCAL_FFMPEG, "-v", "error", "-xerror", *options, "-map", "0:V:0",
            "-map", "1:a:0" if audio else "0:a:0?", "-c", "copy", "-map_metadata", "-1",
            "-map_metadata:s", "-1", "-map_chapters", "-1", "-movflags", "+faststart", str(target),
        ], timeout=3600)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        raise AdaptiveFailure("adaptive_media_processing_failed") from None
    if result.returncode or not target.is_file() or not target.stat().st_size:
        raise AdaptiveFailure("adaptive_media_processing_failed")
    key, size = checksum(target), target.stat().st_size
    target.replace(root / "objects" / key)
    return dict(sha256=key, bytes=size)
