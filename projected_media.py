"""Read Apple projected-media signaling from an MP4 or QuickTime video track."""

from struct import error as StructError, unpack


PROJECTIONS = {b"equi": "360", b"hequ": "180"}
PACKINGS = {b"side": "side-by-side", b"over": "top-bottom"}
PREVIEWS = frozenset(f"{angle}-{layout}" for angle in PROJECTIONS.values()
                     for layout in ("mono", *PACKINGS.values()))
FALLBACKS = {
    "multiview": "Multiview APMP projection is unavailable in this player. Showing a flat video preview.",
    "parametric": "Parametric APMP lens projection is unavailable in this player. Showing a flat video preview.",
    "unsupported": "This APMP projection is unavailable in this player. Showing a flat video preview.",
}


def boxes(stream, start, end):
    # Seek past media payloads. Bound work even for files with many tiny boxes.
    for _ in range(4096):
        if start == end:
            return
        if end - start < 8:
            break
        stream.seek(start)
        size, kind = unpack(">I4s", stream.read(8))
        header = 8
        if size == 1:
            if end - start < 16:
                break
            size, = unpack(">Q", stream.read(8))
            header = 16
        elif size == 0:
            size = end - start
        if not header <= size <= end - start:
            break
        yield kind, (start + header, start + size)
        start += size
    raise ValueError("Invalid movie box sequence")


def child(stream, parent, kind):
    matches = [span for name, span in boxes(stream, *parent) if name == kind]
    if len(matches) > 1:
        raise ValueError("Duplicate movie box")
    return matches[0] if matches else None


def payload(stream, span, limit):
    if span is None:
        raise ValueError("Missing movie signaling")
    start, end = span
    if end - start > limit:
        raise ValueError("Movie signaling is too large")
    stream.seek(start)
    return stream.read(end - start)


def full_box(stream, span, length):
    data = payload(stream, span, length + 4)
    if len(data) != length + 4 or data[:4] != bytes(4):
        raise ValueError("Unknown movie signaling format")
    return data[4:]


def required(stream, parent, *supported):
    box = child(stream, parent, b"must")
    if box is None:
        return
    values = payload(stream, box, 1024)
    if len(values) < 4 or len(values) % 4 or values[:4] != bytes(4):
        raise ValueError("Unknown required APMP signaling format")
    types = {values[i:i + 4] for i in range(4, len(values), 4)} - {bytes(4)}
    if not types.issubset(supported) or any(child(stream, parent, kind) is None for kind in types):
        raise ValueError("Unsupported required APMP signaling")


def projection(stream, visual, codec):
    extended = child(stream, visual, b"vexu")
    if extended is None:
        return None
    try:
        proj = child(stream, extended, b"proj")
        if proj is None:
            return None  # Stereo-only VEXU also appears in ordinary spatial video.
        angle = full_box(stream, child(stream, proj, b"prji"), 4)
        if angle == b"rect":
            return None
        if angle == b"prim":
            return "parametric"
        if angle not in PROJECTIONS or child(stream, extended, b"lnsc"):
            return "unsupported"
        required(stream, proj, b"prji", angle)
        if spec := child(stream, proj, angle):
            full_box(stream, spec, 0)
        packing = child(stream, extended, b"pack")
        eyes = child(stream, extended, b"eyes")
        flags = 0
        if eyes:
            required(stream, eyes, b"stri")
            flags = full_box(stream, child(stream, eyes, b"stri"), 1)[0]
        required(stream, extended, b"proj", b"pack", b"eyes")
        if codec in (b"hvc2", b"hev2") or (flags and packing is None):
            return "multiview"
        layout = "mono"
        if packing:
            required(stream, packing, b"pkin")
            kind = full_box(stream, child(stream, packing, b"pkin"), 4)
            if kind not in PACKINGS or (eyes and flags != 3):
                return "unsupported"
            layout = PACKINGS[kind]
        return f"{PROJECTIONS[angle]}-{layout}"
    except ValueError:
        return "unsupported"


def inspect(source):
    """Return the rendering mode of the primary picture or an explicit fallback."""
    try:
        with source.open("rb") as stream:
            movie = child(stream, (0, source.stat().st_size), b"moov")
            if movie is None:
                return None
            tracks = []
            for name, track in boxes(stream, *movie):
                if name != b"trak":
                    continue
                media = child(stream, track, b"mdia")
                handler = child(stream, media, b"hdlr") if media else None
                if not handler or handler[1] - handler[0] < 12:
                    continue
                stream.seek(handler[0] + 8)
                if stream.read(4) != b"vide":
                    continue
                info = child(stream, media, b"minf")
                table = child(stream, info, b"stbl") if info else None
                descriptions = child(stream, table, b"stsd") if table else None
                if not descriptions or descriptions[1] - descriptions[0] < 8:
                    continue
                start, end = descriptions
                entries = [projection(stream, (span[0] + 78, span[1]), codec)
                           for codec, span in boxes(stream, start + 8, end) if span[1] - span[0] >= 78]
                tracks.append(next(iter(entries)) if len(entries) == 1 else
                              "unsupported" if any(entries) else None)
            if len(tracks) > 1 and any(tracks):
                return "unsupported"
            return tracks[0] if tracks else None
    except (OSError, ValueError, StructError):
        return None
