"""Prepare a separate, sanitized Dolby Vision Profile 8.1 viewing copy."""

import re
import struct
import subprocess

from media_tools import LOCAL_FFMPEG, run_media


def _video_probe(path, decoder=(), *, frame=False):
    # Use the packaged FFmpeg so a separate ffprobe install is not needed.
    output = ["-vf", "showinfo", "-frames:v", "1"] if frame else ["-c:v", "copy", "-t", "0"]
    call = run_media([*LOCAL_FFMPEG, "-hide_banner", "-xerror", *decoder, "-i", str(path),
                      "-map", "0:V:0", *output, "-f", "null", "-"], timeout=30)
    if call.returncode:
        raise ValueError("Cannot inspect Dolby Vision media")
    log = call.stderr
    input_details, _, mapping = log.partition(b"Stream mapping:")
    stream = re.search(rb"^  Stream #0:(\d+) -> #0:0", mapping, re.MULTILINE)
    if stream is None:
        raise ValueError("Cannot inspect the selected video track")
    tracks = re.split(rb"^  Stream #0:", input_details, flags=re.MULTILINE)[1:]
    return next((track for track in tracks if track.startswith((stream[1] + b"[", stream[1] + b"("))), b""), mapping


def _profile_81(track, tags):
    if not track:
        return False
    return (any(b"(" + tag + b" /" in track.splitlines()[0] for tag in tags)
            and b"Video: hevc (Main 10)" in track.splitlines()[0]
            and b"yuv420p10le" in track.splitlines()[0]
            and b"bt2020nc/bt2020/smpte2084" in track.splitlines()[0]
            and re.search(rb"DOVI configuration record: version: 1\.\d+, profile: 8, level: \d+, "
                          rb"rpu flag: 1, el flag: 0, bl flag: 1, compatibility id: 1\b", track))


def _boxes(stream, start, end):
    """Read atom boundaries, seeking past program payloads."""
    while start < end:
        stream.seek(start)
        size, kind = struct.unpack(">I4s", stream.read(8))
        header = 8
        if size == 1:
            size, = struct.unpack(">Q", stream.read(8))
            header = 16
        if size < header or start + size > end:
            raise ValueError("Unexpected MP4 atom")
        yield kind, start, start + header, start + size
        start += size


def _strip_configuration_sei(path):
    # FFmpeg filter_units strips packets but passes codec extradata unchanged.
    # Remove non-parameter-set arrays from the generated hvcC. Replace freed
    # bytes with a new padding atom so no media offsets move.
    def decoder_boxes(stream, start, end, hierarchy):
        for kind, box, payload, stop in _boxes(stream, start, end):
            if kind != hierarchy[0]:
                continue
            if len(hierarchy) == 1:
                yield box, payload, stop
            else:
                fixed_fields = {b"stsd": 8, b"dvh1": 78}.get(kind, 0)
                yield from decoder_boxes(stream, payload + fixed_fields, stop, hierarchy[1:])

    with path.open("r+b") as stream:
        (box, payload, stop), = decoder_boxes(
            stream, 0, path.stat().st_size, (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd", b"dvh1", b"hvcC")
        )
        length = stop - payload
        if payload - box != 8 or not 23 <= length <= 65536:
            raise ValueError("Invalid HEVC configuration box")
        stream.seek(payload)
        data = stream.read(length)
        arrays = []
        cursor = 23
        for _ in range(data[22]):
            start = cursor
            header, count = struct.unpack_from(">BH", data, cursor)
            kind = header & 63
            cursor += 3
            for _ in range(count):
                unit_length, = struct.unpack_from(">H", data, cursor)
                cursor += 2
                if unit_length < 2 or cursor + unit_length > length or ((data[cursor] >> 1) & 63) != kind:
                    raise ValueError("Invalid HEVC configuration unit")
                cursor += unit_length
            if kind in (32, 33, 34):
                arrays.append(data[start:cursor])
        if cursor != length or not arrays:
            raise ValueError("Invalid HEVC configuration")
        sanitized = data[:22] + bytes([len(arrays)]) + b"".join(arrays)
        removed = length - len(sanitized)
        if removed:
            if removed < 8:
                raise ValueError("Invalid HEVC configuration padding")
            stream.seek(box)
            stream.write(struct.pack(">I4s", len(sanitized) + 8, b"hvcC") + sanitized)
            stream.write(struct.pack(">I4s", removed, b"free") + bytes(removed - 8))


def prepare_dolby_viewing(source, target, input_format=None):
    """Keep single-layer Dolby Vision RPU for eligible PQ HEVC, with regular HDR as fallback."""
    decoder = ["-f", input_format] if input_format else []
    try:
        source_track, _ = _video_probe(source, decoder)
        if not _profile_81(source_track, (b"hvc1", b"dvh1")):
            return None
        result = run_media([
            *LOCAL_FFMPEG, "-v", "error", "-xerror", *decoder, "-i", str(source),
            "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_metadata:s", "-1",
            "-map_chapters", "-1", "-c:v", "copy",
            "-bsf:v", "filter_units=pass_types=0-31|35-38|62", "-c:a", "aac", "-af", "asidedata=mode=delete",
            "-strict", "unofficial", "-tag:v", "dvh1", "-movflags", "+faststart", str(target),
        ])
        if result.returncode:
            raise ValueError("Cannot remux Dolby Vision media")
        _strip_configuration_sei(target)
        track, decoded = _video_probe(target, frame=True)
        side_data = track.partition(b"    Side data:")[2].splitlines()
        if (not _profile_81(track, (b"dvh1",)) or
                any(line.strip() and not line.lstrip().startswith((
                    b"DOVI configuration record:", b"Mastering display metadata:", b"Content light level metadata:"
                )) for line in side_data)):
            raise ValueError("Cannot retain a supported Dolby Vision configuration")
        if b"side data - Dolby Vision Metadata:" not in decoded or b"side data - Dolby Vision RPU Data:" not in decoded:
            raise ValueError("Cannot decode Dolby Vision frame metadata")
        return target
    except (OSError, ValueError, struct.error, subprocess.TimeoutExpired):
        target.unlink(missing_ok=True)
        return None
