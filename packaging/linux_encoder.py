"""Stage the Linux x86_64 FFmpeg encoder binary for .deb packaging.

Architecture selection is performed by the caller; this module just
materializes prebuilt inputs from a pinned upstream archive so it can
be exercised on any host (including Windows) by supplying the archive.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ARCHIVE_NAME = "ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-8.1.tar.xz"
ARCHIVE_STEM = "ffmpeg-n8.1.3-1018-g945159fc5b-linux64-gpl-8.1"
ARCHIVE_SHA256 = "3bd3f0fbc19de29dc1ab395ca8539cd4f202d6a95be6a7ff7a8e2ddb966f92da"
ARCHIVE_URL = (
    "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/"
    f"autobuild-2026-11-30-12-45/{ARCHIVE_NAME}"
)
ENV_OVERRIDE = "CUEPORCH_LINUX_FFMPEG_ARCHIVE"

_MEMBERS = {
    f"{ARCHIVE_STEM}/bin/ffmpeg": "ffmpeg",
    f"{ARCHIVE_STEM}/LICENSE.txt": "FFMPEG-LICENSE.txt",
}


def _sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _download(url: str, dest: Path) -> None:
    fd, name = tempfile.mkstemp(dir=dest.parent, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as out, urllib.request.urlopen(url, timeout=120) as resp:
            shutil.copyfileobj(resp, out)
        digest = _sha256(Path(name))
        if digest != ARCHIVE_SHA256:
            raise RuntimeError(f"SHA256 mismatch for download from {url}: {digest}")
        os.replace(name, dest)
    finally:
        Path(name).unlink(missing_ok=True)


def _locate_archive(scratch: Path) -> Path:
    override = os.environ.get(ENV_OVERRIDE)
    if override:
        return Path(override)
    cached = scratch / ARCHIVE_NAME
    if not cached.is_file():
        _download(ARCHIVE_URL, cached)
    return cached


def stage_linux_encoder(scratch: Path) -> None:
    scratch = Path(scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    archive = _locate_archive(scratch)

    digest = _sha256(archive)
    if digest != ARCHIVE_SHA256:
        raise RuntimeError(f"SHA256 mismatch for {archive}: {digest}")

    with tarfile.open(archive, "r:xz") as tar:
        for member_name, out_name in _MEMBERS.items():
            member = tar.getmember(member_name)
            if not member.isfile():
                raise RuntimeError(f"{member_name} is not a regular file")
            with tar.extractfile(member) as src, (scratch / out_name).open("wb") as dst:
                shutil.copyfileobj(src, dst)

    (scratch / "ffmpeg").chmod(0o755)
