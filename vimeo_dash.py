"""Resolve clear, single-period static DASH recordings from Vimeo."""

from dataclasses import dataclass
import re
from urllib.parse import urljoin
from xml.etree import ElementTree as XML

from vimeo_adaptive import (
    AdaptiveFailure, MAX_PLAYLIST, MAX_RECORDING, MAX_SEGMENTS, assemble, stage_segments,
)


NAMESPACE = "{urn:mpeg:dash:schema:mpd:2011}"
NUMBER = re.compile(r"[0-9]{1,18}")
TEMPLATE = re.compile(r"\$(?:(RepresentationID|Number|Time|Bandwidth)(?:%0([1-9]|1[0-8])d)?|)\$")
ID = re.compile(r"[a-zA-Z0-9_.-]{1,120}")
DURATION = re.compile(r"PT(?:(\d{1,3})H)?(?:(\d{1,3})M)?(?:(\d{1,6})(?:\.(\d{1,6}))?S)?")


@dataclass
class Track:
    kind: str
    base: str
    language: str
    initialization: str
    segments: list[str]


def invalid():
    return AdaptiveFailure("invalid_dash_manifest")


def unsupported():
    return AdaptiveFailure("unsupported_dash_manifest")


def number(value, default=None):
    if value is None and default is not None:
        return default
    if not value or not NUMBER.fullmatch(value):
        raise invalid()
    return int(value)


def document(fetch, url):
    with fetch(url) as response:
        raw = response.read(MAX_PLAYLIST + 1)
        base = response.geturl()
    if len(raw) > MAX_PLAYLIST:
        raise AdaptiveFailure("adaptive_playlist_too_large")
    try:
        text = raw.decode("utf-8-sig")
        if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
            raise unsupported()
        mpd = XML.fromstring(text)
    except (UnicodeDecodeError, XML.ParseError):
        raise invalid() from None
    if mpd.tag != NAMESPACE + "MPD":
        raise invalid()
    if mpd.get("type", "static") != "static":
        raise AdaptiveFailure("adaptive_recording_not_complete")
    for element in mpd.iter():
        if (element.tag in (NAMESPACE + "ContentProtection", NAMESPACE + "SegmentBase")
                or any(key.startswith("{http://www.w3.org/1999/xlink}") for key in element.attrib)):
            raise unsupported()
        if element.tag.startswith(NAMESPACE):
            element.tag = element.tag[len(NAMESPACE):]
    if len(mpd.findall("Period")) != 1:
        raise unsupported()
    return base, mpd


def base_url(parent, element):
    urls = element.findall("BaseURL")
    if not urls:
        return parent
    if len(urls) != 1 or not urls[0].text or not urls[0].text.strip():
        raise unsupported()
    return urljoin(parent, urls[0].text.strip())


def expand(template, values):
    if not template:
        raise invalid()
    # Match each token before substitution so a literal escaped dollar stays literal.
    parts = re.split(TEMPLATE, template)
    result = parts[0]
    if "$" in result:
        raise unsupported()
    for token, width, literal in zip(parts[1::3], parts[2::3], parts[3::3]):
        if "$" in literal or (token is not None and token not in values):
            raise unsupported()
        value = "$" if token is None else values[token]
        if width:
            if not isinstance(value, int):
                raise invalid()
            value = str(value).zfill(int(width))
        result += str(value) + literal
    return result


def duration_ticks(value, scale):
    match = DURATION.fullmatch(value or "")
    if not match or not any(match.groups()):
        raise unsupported()
    hours, minutes, seconds, microseconds = match.groups()
    whole = int(hours or 0) * 3600 + int(minutes or 0) * 60 + int(seconds or 0)
    usecs = whole * 1000000 + int((microseconds or "").ljust(6, "0"))
    if not 0 < usecs <= 7 * 24 * 60 * 60 * 1000000:
        raise unsupported()
    return (usecs * scale + 999999) // 1000000


def segment_times(config, timeline, duration):
    end_offset = number(config.get("presentationTimeOffset"), 0)
    scale = number(config.get("timescale"), 1)
    if not scale:
        raise invalid()
    if timeline is None:
        step = number(config.get("duration"))
        if not step:
            raise invalid()
        end = end_offset + duration_ticks(duration, scale)
        count = (end - end_offset + step - 1) // step
        if count > MAX_SEGMENTS:
            raise AdaptiveFailure("adaptive_recording_too_large")
        return list(range(end_offset, end, step))
    entries = timeline.findall("S")
    result, start = [], 0
    for index, entry in enumerate(entries):
        start = number(entry.get("t"), start)
        step = number(entry.get("d"))
        if not step:
            raise invalid()
        if entry.get("r") == "-1":
            end = (number(entries[index + 1].get("t")) if index + 1 < len(entries)
                   else end_offset + duration_ticks(duration, scale))
            count = (end - start + step - 1) // step
        else:
            count = number(entry.get("r"), 0) + 1
        if count <= 0:
            raise invalid()
        if len(result) + count > MAX_SEGMENTS:
            raise AdaptiveFailure("adaptive_recording_too_large")
        result.extend(start + step * offset for offset in range(count))
        start += step * count
    return result


def addressing(levels, representation, duration):
    configs = [entry for node in levels for entry in node if entry.tag in ("SegmentList", "SegmentTemplate")]
    if not configs or len({entry.tag for entry in configs}) != 1:
        raise unsupported()
    if configs[-1].tag == "SegmentList":
        selected = configs[-1]
        init = selected.find("Initialization")
        segments = selected.findall("SegmentURL")
        if (init is None or not init.get("sourceURL") or init.get("range") is not None
                or any(not entry.get("media") or "mediaRange" in entry.attrib or "indexRange" in entry.attrib
                       for entry in segments)):
            raise unsupported()
        return init.get("sourceURL"), [entry.get("media") for entry in segments]
    config, timeline = {}, None
    for entry in configs:
        config.update(entry.attrib)
        if (override := entry.find("SegmentTimeline")) is not None:
            timeline = override
    identifier = representation.get("id", "")
    if not ID.fullmatch(identifier):
        raise invalid()
    values = dict(RepresentationID=identifier, Bandwidth=number(representation.get("bandwidth"), 0))
    initialization = expand(config.get("initialization"), values)
    start = number(config.get("startNumber"), 1)
    times = segment_times(config, timeline, duration)
    segments = [expand(config.get("media"), values | dict(Number=index, Time=t))
                for index, t in enumerate(times, start)]
    return initialization, segments


def tracks(fetch, url):
    base, mpd = document(fetch, url)
    period = mpd.find("Period")
    base = base_url(base_url(base, mpd), period)
    duration = period.get("duration") or mpd.get("mediaPresentationDuration")
    result, total = [], 0
    groups = period.findall("AdaptationSet")
    if len(groups) > 32:
        raise unsupported()
    for group in groups:
        candidates = []
        for rep in group.findall("Representation"):
            mime = rep.get("mimeType", group.get("mimeType", ""))
            kind = mime.split("/", 1)[0] if mime else group.get("contentType", "")
            if kind in ("audio", "video") and mime in ("", "audio/mp4", "video/mp4"):
                candidates.append((rep, kind))
        if not candidates:
            continue
        if len({kind for _, kind in candidates}) != 1:
            raise unsupported()
        best, kind = max(candidates, key=lambda item: (number(item[0].get("height"), 0),
                                                       number(item[0].get("bandwidth"), 0)))
        initialization, segments = addressing((mpd, period, group, best), best, duration)
        if not segments:
            raise invalid()
        total += len(segments)
        if total > MAX_SEGMENTS:
            raise AdaptiveFailure("adaptive_recording_too_large")
        # Only copy standardized three-letter media tags, never embedded metadata.
        language = best.get("lang", group.get("lang", ""))
        result.append(Track(kind, base_url(base_url(base, group), best),
                            language if re.fullmatch("[a-z]{3}", language) else "", initialization, segments))
    if not any(track.kind == "video" for track in result):
        raise unsupported()
    return result


def store(root, temporary, fetch, url, capacity):
    inputs, maps, audio_metadata = [], [], []
    remaining = MAX_RECORDING
    audio_index = 0
    for index, track in enumerate(tracks(fetch, url)):
        options, remaining = stage_segments(fetch, track.base, track.initialization, track.segments,
                                            temporary / f"track-{index}", capacity, remaining)
        inputs.extend(options)
        maps.extend(["-map", f"{index}:{'V' if track.kind == 'video' else 'a'}:0"])
        if track.kind == "audio":
            if track.language:
                audio_metadata.extend([f"-metadata:s:a:{audio_index}", f"language={track.language}"])
            audio_index += 1
    return assemble(root, temporary, inputs, maps, capacity, remaining, audio_metadata)
