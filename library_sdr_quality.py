"""Create bounded, disposable SDR viewing copies without serving source files."""

import subprocess
from time import time

from filelock import FileLock, Timeout

from media_tools import HDR_TRANSFERS, prepare_screening, video_properties


MAX_BYTES = 256 * 1024 * 1024
CACHE_ENTRIES = 2
MAX_AGE = 24 * 3600
# Existing export and host recovery ignore disposable .render-* directories.
CACHE_DIRECTORY = ".render-sdr-quality"


def retained_source(root, work, standard):
    original = next((entry for entry in work["files"] if entry["role"] == "original"), None)
    if not original or not standard or original["sha256"] == standard["sha256"]:
        return None
    source = root / "objects" / original["sha256"]
    return source if source.is_file() else None


def source_for(root, work, standard):
    source = retained_source(root, work, standard)
    if source is None:
        return None
    media = video_properties(str(source))
    if (media.get("color_transfer") in HDR_TRANSFERS or media.get("dolby_vision")
            or not media.get("width") or not media.get("height")):
        return None
    baseline = video_properties(str(root / "objects" / standard["sha256"]))
    if not baseline.get("width") or not baseline.get("height"):
        return None
    long_side, short_side = sorted((media["width"], media["height"]), reverse=True)
    lower_long, lower_short = sorted((baseline["width"], baseline["height"]), reverse=True)
    ratio = min(3840 / long_side, 2160 / short_side, 1)
    if long_side * ratio < lower_long + 2 or short_side * ratio < lower_short + 2:
        return None
    return source, int(short_side * ratio / 2) * 2


def cache_path(root, source):
    return root / CACHE_DIRECTORY / (source.name + ".mp4")


def prepare(root, source):
    target = cache_path(root, source)
    pending = target.parent / ".preparing.mp4"
    try:
        target.parent.mkdir(exist_ok=True)
        with FileLock(target.parent / ".prepare.lock", timeout=0):
            if target.is_file() and time() - target.stat().st_mtime < MAX_AGE:
                return True
            pending.unlink(missing_ok=True)
            cached = sorted(target.parent.glob("*.mp4"), key=lambda item: item.stat().st_mtime, reverse=True)
            for index, item in enumerate(cached):
                if item == target or index >= CACHE_ENTRIES - 1 or time() - item.stat().st_mtime >= MAX_AGE:
                    item.unlink()
            try:
                # FFmpeg uses the extension to choose the output container.
                duration = prepare_screening(source, pending, strip_metadata=True, high_quality_limit=MAX_BYTES)
                expected = video_properties(str(source)).get("duration")
                if expected and (duration is None or duration + 1 < expected):
                    return False
                if pending.stat().st_size >= MAX_BYTES - 1024 * 1024:
                    return False
                pending.replace(target)
                return True
            finally:
                pending.unlink(missing_ok=True)
    except (OSError, Timeout, ValueError, subprocess.TimeoutExpired):
        return False
