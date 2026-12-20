"""Prepare the browser-compatible copy retained for exact-cut screenings."""

import json
import math
import re
import os
import subprocess
import time
from bisect import bisect_right
from contextlib import contextmanager
from functools import lru_cache
from threading import BoundedSemaphore, Lock


LOCAL_FFMPEG = ["ffmpeg", "-nostdin", "-protocol_whitelist", "file,pipe"]
REVIEW_FRAME_PROBES = BoundedSemaphore(2)
REVIEW_FRAME_OUTPUT_LIMIT = 1024 * 1024
REVIEW_FRAME_MAX_TIME = 7 * 86400
REVIEW_FRAME_WINDOWS = {}
REVIEW_FRAME_WINDOWS_LOCK = Lock()
HDR_TRANSFERS = {"smpte2084": "HDR (PQ)", "arib-std-b67": "HDR (HLG)"}
GIF_MAX_DIMENSION = 480
GIF_FPS = 12


def run_media(args, timeout=None, stopping=None, *, cwd=None, input_bytes=None):
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    if stopping is None:
        return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=flags, cwd=cwd, input=input_bytes)
    if stopping.is_set():
        raise InterruptedError("The service is closing.")
    deadline = time.monotonic() + timeout if timeout is not None else None
    stdin = subprocess.PIPE if input_bytes is not None else None
    with subprocess.Popen(args, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags,
                          cwd=cwd) as process:
        try:
            while not stopping.is_set():
                remaining = 0.4 if deadline is None else deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    stdout, stderr = process.communicate(input_bytes, timeout=min(remaining, 0.4))
                    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
                except subprocess.TimeoutExpired:
                    input_bytes = None
                    continue
            raise InterruptedError("The service is closing.")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


def format_duration(seconds):
    """Format a duration in seconds as M:SS or H:MM:SS for display."""
    if (
        isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not math.isfinite(seconds)
        or seconds < 0
    ):
        return None
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _ffprobe_metadata(path, *, decoder=(), stopping=None):
    """Read video stream dimensions and duration via ffprobe when available."""
    args = [
        "ffprobe",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        *decoder,
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,color_space,color_primaries,color_transfer:format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        result = run_media(args, timeout=15, stopping=stopping)
    except InterruptedError:
        raise
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode:
        return {}
    try:
        payload = json.loads(result.stdout.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    stream = (payload.get("streams") or [{}])[0] if isinstance(payload, dict) else {}
    fmt = payload.get("format") or {} if isinstance(payload, dict) else {}
    raw_duration = fmt.get("duration")
    duration = None
    if raw_duration is not None:
        try:
            parsed = float(raw_duration)
            if math.isfinite(parsed) and parsed >= 0:
                duration = parsed
        except (TypeError, ValueError):
            duration = None
    width = stream.get("width") if isinstance(stream, dict) else None
    height = stream.get("height") if isinstance(stream, dict) else None
    return {
        "width": int(width) if isinstance(width, int) and width > 0 else None,
        "height": int(height) if isinstance(height, int) and height > 0 else None,
        "color_space": stream.get("color_space") if isinstance(stream, dict) else None,
        "color_primaries": stream.get("color_primaries") if isinstance(stream, dict) else None,
        "color_transfer": stream.get("color_transfer") if isinstance(stream, dict) else None,
        "duration": duration,
    }


def probe_media(path, *, decoder=(), stopping=None):
    """Fast probe combining ffprobe (for accurate container duration) and ffmpeg probe."""
    info = _ffprobe_metadata(path, decoder=decoder, stopping=stopping)
    if info.get("width") and info.get("duration") is not None:
        return info
    fallback = probe_video(path, decoder=decoder, stopping=stopping)
    merged = dict(fallback)
    for key in ("width", "height", "duration", "color_space", "color_primaries", "color_transfer"):
        if merged.get(key) is None and info.get(key) is not None:
            merged[key] = info[key]
    return merged


def poster_seek_seconds(duration):
    """Choose a fast representative keyframe timestamp for a poster frame."""
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration):
        return 0.0
    if duration >= 10.0:
        return min(max(1.0, duration * 0.1), 10.0)
    if duration >= 2.0:
        return min(1.0, duration / 2.0)
    return 0.0


def extract_poster(source, target, *, input_format=None, duration=None, width=640, stopping=None):
    """Extract a crisp poster JPEG via fast input keyframe seek."""
    seek = poster_seek_seconds(duration)
    format_args = ["-f", input_format] if input_format else []
    max_width = max(160, min(1920, int(width)))
    candidates = [seek, 0.0] if seek > 0 else [0.0]
    for position in candidates:
        seek_args = ["-ss", f"{position:.3f}"] if position > 0 else []
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        try:
            result = run_media(
                [
                    *LOCAL_FFMPEG,
                    "-hide_banner",
                    "-v",
                    "error",
                    *seek_args,
                    *format_args,
                    "-i",
                    str(source),
                    "-map",
                    "0:V:0",
                    "-frames:v",
                    "1",
                    "-map_metadata",
                    "-1",
                    "-vf",
                    f"scale=w='min({max_width},iw)':h=-2",
                    "-q:v",
                    "3",
                    "-threads",
                    "2",
                    "-update",
                    "1",
                    str(target),
                ],
                timeout=15,
                stopping=stopping,
            )
        except InterruptedError:
            raise
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0 and target.is_file() and target.stat().st_size > 0:
            return True
    return False


def prepare_screening(source, target, input_format=None, *, interval=None, full_resolution=False, stopping=None,
                      credit_metadata=None, strip_metadata=False, progress=None, high_quality_limit=None):
    format_option = ["-f", input_format] if input_format else []
    decoder = list(format_option)
    clip = []
    if interval is not None:
        start, end = interval
        decoder.extend(["-ss", f"{start:.3f}"])
        clip = ["-t", f"{end - start:.3f}"]
    width = "trunc(iw/2)*2" if full_resolution else "min(1280,iw)"
    filters = f"scale=w='{width}':h=-2"
    if high_quality_limit:
        filters = ("scale=w='min(iw,if(gte(iw,ih),3840,2160))':"
                   "h='min(ih,if(gte(iw,ih),2160,3840))':"
                   "force_original_aspect_ratio=decrease:force_divisible_by=2")
    properties = probe_video(source, decoder=format_option, stopping=stopping)
    if progress is not None:
        progress["duration"] = properties.get("duration")
    output_color = []
    if properties.get("color_transfer") in HDR_TRANSFERS:
        filters += (
            ",zscale=t=linear:npl=100,format=gbrpf32le,tonemap=hable:desat=0"
            ",zscale=p=bt709:t=bt709:m=bt709:r=limited,format=yuv420p"
            ",sidedata=mode=delete:type=MASTERING_DISPLAY_METADATA"
            ",sidedata=mode=delete:type=CONTENT_LIGHT_LEVEL"
            ",sidedata=mode=delete:type=DYNAMIC_HDR_PLUS"
        )
        output_color = ["-color_primaries", "bt709", "-color_trc", "bt709",
                        "-colorspace", "bt709", "-color_range", "tv"]
    if strip_metadata:
        filters += ",sidedata=mode=delete"
    result = run_media(
        [
            *LOCAL_FFMPEG,
            "-v",
            "error",
            *decoder,
            "-i",
            str(source),
            *(["-protocol_whitelist", "file,pipe", "-f", "ffmetadata", "-i", str(credit_metadata)] if credit_metadata else []),
            *clip,
            "-map",
            "0:V:0",
            "-map",
            "0:a:0?",
            "-map_metadata",
            "1" if credit_metadata else "-1",
              *(["-map_metadata:s", "-1", "-map_chapters", "-1"] if strip_metadata else []),
            "-vf",
            filters,
              *(["-af", "asidedata=mode=delete"] if strip_metadata else []),
            *output_color,
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-crf",
            "23",
            "-c:a",
            "aac",
            *(["-pix_fmt", "yuv420p"] if interval is not None or high_quality_limit else []),
            *(["-preset", "veryfast", "-fs", str(high_quality_limit)] if high_quality_limit else []),
            "-movflags",
            "+faststart",
            "-progress",
            str(progress["path"]) if progress is not None else "pipe:1",
            str(target),
        ],
        stopping=stopping, timeout=90 if high_quality_limit else None,
    )
    if result.returncode or not target.is_file() or not target.stat().st_size:
        raise ValueError("Unable to prepare the screening copy")
    progress_data = progress["path"].read_bytes() if progress is not None else result.stdout
    duration = [
        int(value)
        for line in progress_data.splitlines()
        for key, _, value in [line.partition(b"=")]
        if key == b"out_time_us" and value.isdigit()
    ]
    return duration[-1] / 1_000_000 if duration else None


def hdr_compatible(media):
    return (
        media.get("color_transfer") in HDR_TRANSFERS
        and media.get("color_primaries") == "bt2020"
        and media.get("color_space") in ("bt2020nc", "bt2020c")
    )


def prepare_hdr_playback(source, target, input_format=None, *, properties=None):
    """Encode only the program picture and first sound track for HDR viewing."""
    decoder = ["-f", input_format] if input_format else []
    media = probe_video(source, decoder=decoder) if properties is None else properties
    if not hdr_compatible(media):
        return None
    result = run_media([
        *LOCAL_FFMPEG, "-v", "error", "-filter_threads", "2", *decoder, "-i", str(source),
        "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_metadata:s", "-1",
        "-map_chapters", "-1",
        "-vf", "scale=w='min(3840,iw)':h='min(2160,ih)':force_original_aspect_ratio=decrease:"
               "force_divisible_by=2:out_range=tv,format=yuv420p10le,sidedata=mode=delete",
        "-af", "asidedata=mode=delete",
        "-c:v", "libvpx-vp9", "-profile:v", "2", "-deadline", "realtime", "-cpu-used", "6",
        "-crf", "24", "-b:v", "0", "-row-mt", "1", "-threads", "2",
        "-color_primaries", "bt2020", "-color_trc", media["color_transfer"], "-colorspace", media["color_space"],
        "-color_range", "tv", "-c:a", "libopus", str(target),
    ])
    if result.returncode == 0 and target.is_file() and target.stat().st_size:
        return target
    return None


def make_gif(source, target, start, end):
    result = run_media(
        [
            *LOCAL_FFMPEG,
            "-v", "error", "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(source),
            "-filter_complex_threads", "1",
            "-filter_complex",
            f"[0:V:0]fps={GIF_FPS},scale=w='min({GIF_MAX_DIMENSION},iw)':"
            f"h='min({GIF_MAX_DIMENSION},ih)':force_original_aspect_ratio=decrease:"
            "force_divisible_by=2:flags=lanczos,split[a][b];"
            "[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer",
            "-an", "-t", f"{end - start:.3f}", "-loop", "0", str(target),
        ],
        timeout=180,
    )
    if result.returncode or not target.is_file() or not target.stat().st_size:
        raise ValueError("Unable to make an animated GIF from this selection.")


def parse_review_frame_times(output, start, end):
    lines = output.splitlines()
    time_bases = [match for line in lines if (match := re.fullmatch(rb"#tb 0: (\d+)/(\d+)", line))]
    if len(time_bases) != 1:
        raise ValueError("Frame timestamps are unavailable.")
    numerator, denominator = map(int, time_bases[0].groups())
    if not numerator or not denominator:
        raise ValueError("Invalid frame timestamp scale.")
    frames = set()
    for line in lines:
        if not line or line.startswith(b"#"):
            continue
        fields = line.split(b",", 3)
        if len(fields) != 4 or fields[0].strip() != b"0":
            raise ValueError("Invalid frame timestamp record.")
        position = int(fields[2]) * numerator / denominator
        if start <= position <= end:
            frames.add(position)
    return tuple(sorted(frames))


@contextmanager
def review_frame_probe():
    if not REVIEW_FRAME_PROBES.acquire(blocking=False):
        raise ValueError("Frame timestamp probes are busy.")
    deadline = time.monotonic() + 8

    try:
        yield deadline
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError("Frame timestamps are unavailable.") from error
    finally:
        REVIEW_FRAME_PROBES.release()


def _review_frame_window(path, start, end, deadline):
    key = (path, start, end)
    with REVIEW_FRAME_WINDOWS_LOCK:
        frames = REVIEW_FRAME_WINDOWS.get(key)
    if frames is not None:
        return frames
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ValueError("Frame timestamp probe timed out.")
    # Stream-copy only the chosen video. Read past the requested boundary for reordered packets.
    probe = run_media([
        *LOCAL_FFMPEG, "-v", "error", "-copyts", "-start_at_zero",
        "-ss", str(start), "-t", str(end - start + 2), "-i", str(path),
        "-map", "0:V:0", "-c:v", "copy", "-fs", str(REVIEW_FRAME_OUTPUT_LIMIT),
        "-f", "framecrc", "-",
    ], timeout=remaining)
    if probe.returncode or len(probe.stdout) >= REVIEW_FRAME_OUTPUT_LIMIT:
        raise ValueError("Frame timestamps are unavailable.")
    frames = parse_review_frame_times(probe.stdout, start, end)
    with REVIEW_FRAME_WINDOWS_LOCK:
        if len(REVIEW_FRAME_WINDOWS) >= 32:
            del REVIEW_FRAME_WINDOWS[next(iter(REVIEW_FRAME_WINDOWS))]
        REVIEW_FRAME_WINDOWS[key] = frames
    return frames


def review_frame_times(path, bucket):
    with review_frame_probe() as deadline:
        return _review_frame_window(path, max(0, bucket - 2), bucket + 12, deadline)


def review_frame_step(path, position, direction, duration):
    bucket = int(position) // 10 * 10
    start = max(0, bucket - 2)
    end = bucket + 12
    limit = min(REVIEW_FRAME_MAX_TIME + 12, duration + 1) if duration is not None else REVIEW_FRAME_MAX_TIME + 12
    with review_frame_probe() as deadline:
        frames = _review_frame_window(path, start, end, deadline)
        width = end - start
        # Search adjoining windows of increasing size so a long-held frame needs
        # logarithmically many probes within one deadline and one request.
        while True:
            index = bisect_right(frames, position + .000001)
            target = index if direction == "next" else index - 2
            if 0 <= target < len(frames):
                # Seek just inside the target frame, accounting for adjacent short frames.
                gap = frames[target + 1] - frames[target] if target + 1 < len(frames) else float("inf")
                return frames[target] + min(.001, gap / 3)
            if direction == "next":
                if end >= limit:
                    return None
                following = min(limit, end + width)
                frames = tuple(sorted(set(frames).union(_review_frame_window(path, end, following, deadline))))
                end = following
            else:
                if start == 0:
                    return None
                preceding = max(0, start - width)
                frames = tuple(sorted(set(frames).union(_review_frame_window(path, preceding, start, deadline))))
                start = preceding
            width *= 2


@lru_cache(maxsize=256)
def _video_properties(path):
    return probe_video(path)


def video_properties(path, *, stopping=None):
    """Read the primary video stream's dimensions, frame rate and color tags."""
    if stopping is not None:
        return probe_video(path, stopping=stopping)
    return _video_properties(path)


def probe_video(path, *, decoder=(), stopping=None):
    try:
        result = run_media(
            [
                *LOCAL_FFMPEG,
                "-hide_banner",
                *decoder,
                "-i",
                str(path),
            ],
            timeout=10,
            stopping=stopping,
        )
    except InterruptedError:
        raise
    except (OSError, subprocess.TimeoutExpired):
        return {}
    description = result.stderr.decode("utf-8", errors="replace")
    audio = re.search(r"Audio: ([^,\r\n]+)(?:, (\d+ Hz), ([^,\r\n]+))?", description)
    audio_info = ", ".join(part for part in audio.groups() if part) if audio else None
    duration = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", description)
    for line in description.splitlines():
        if "Video:" not in line or "(attached pic)" in line:
            continue
        size = re.search(r"\b([1-9]\d{1,4})x([1-9]\d{1,4})\b", line)
        rate = re.search(r"(\d+(?:\.\d+)?) fps\b", line)
        # FFmpeg lists matrix, primaries and transfer in this order. It
        # collapses the tuple when all three descriptors use the same name.
        colors = re.search(r", \w+\((?:(?:tv|pc), )?([\w-]+)(?:/([\w-]+)/([\w-]+))?[,)]", line)
        matrix = primaries = transfer = None
        dynamic_range = None
        if colors:
            matrix, primaries, transfer = colors.groups()
            if primaries is None and transfer is None:
                primaries = transfer = matrix
            dynamic_range = HDR_TRANSFERS.get(transfer)
            if matrix == primaries == transfer == "bt709":
                dynamic_range = "SDR (BT.709)"
        return {
            "width": int(size[1]) if size else None,
            "height": int(size[2]) if size else None,
            "fps": float(rate[1]) if rate else None,
            "audio": audio_info,
            "color_space": matrix,
            "color_primaries": primaries,
            "color_transfer": transfer,
            "dolby_vision": bool(re.search(r"DOVI configuration record|Dolby Vision", description, re.I)),
            "dynamic_range": dynamic_range,
            "duration": (int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])) if duration else None,
        }
    return {}
