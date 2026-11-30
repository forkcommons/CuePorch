"""Stage private DASH/CMAF for a retained cut using in-process CENC.

FFmpeg produces clear H.264/AAC CMAF in a private scratch directory. Only
complete encrypted generations are committed. The caller owns the returned key
in memory and must supply authorization, licensing and durable key custody
before delivery. This profile has one H.264 rendition and optional AAC audio.
Clear Key acceptance demonstrates decode, not a production CDM policy or
protection from actors with access to the packaging process or scratch space.
"""

from base64 import b64encode
from dataclasses import dataclass, field
from pathlib import Path
import re
from secrets import token_bytes
from struct import pack, unpack_from
from shutil import rmtree
from tempfile import TemporaryDirectory, mkdtemp
from uuid import UUID
from xml.etree import ElementTree as ET

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from media_tools import LOCAL_FFMPEG, run_media


MPD = "urn:mpeg:dash:schema:mpd:2011"
CENC = "urn:mpeg:cenc:2013"
COMMON = UUID("1077efec-c0b2-4d02-ace3-3c1e52e2fb4b")
MAX_FRAGMENT = 32 * 1024 * 1024
CHUNK = re.compile(r"chunk-stream([01])-([0-9]{5,})\.m4s")
INIT = "init-stream$RepresentationID$.m4s"
MEDIA = "chunk-stream$RepresentationID$-$Number%05d$.m4s"


@dataclass(frozen=True)
class GenerationKey:
    kid: bytes
    key: bytes = field(repr=False)


def atom(kind, body):
    return pack(">I4s", len(body) + 8, kind) + body


def uint(data, offset=0):
    if offset + 4 > len(data):
        raise ValueError("Incomplete CMAF box.")
    return unpack_from(">I", data, offset)[0]


def atoms(data):
    offset = 0
    while offset < len(data):
        size = uint(data, offset)
        if size < 8 or size > len(data) - offset:
            raise ValueError("Unsupported CMAF box size.")
        yield data[offset + 4:offset + 8], data[offset + 8:offset + size]
        offset += size


def common_pssh(kid):
    return atom(b"pssh", b"\x01\0\0\0" + COMMON.bytes + pack(">I", 1) + kid + pack(">I", 0))


def protected_init(data, codec, kid, signal=None):
    def transform(raw, path):
        rewritten = []
        matched = False
        for kind, body in atoms(raw):
            if kind == path[0]:
                if matched:
                    raise ValueError("CMAF initialization contains multiple tracks or sample entries.")
                matched = True
                if len(path) > 1:
                    body = transform(body, path[1:])
                else:
                    if body[:8] != b"\0\0\0\0\0\0\0\x01":
                        raise ValueError("Unsupported CMAF sample description.")
                    [(original, original_body)] = list(atoms(body[8:]))
                    if original != codec:
                        raise ValueError("Unexpected CMAF codec.")
                    if original == b"avc1":
                        configs = [entry for name, entry in atoms(original_body[78:]) if name == b"avcC"]
                        if len(configs) != 1 or len(configs[0]) < 5 or configs[0][4] & 3 != 3:
                            raise ValueError("CENC requires four-byte H.264 NAL lengths.")
                    sinf = atom(
                        b"sinf",
                        atom(b"frma", original)
                        + atom(b"schm", b"\0\0\0\0cenc\0\x01\0\0")
                        + atom(b"schi", atom(b"tenc", b"\0\0\0\0\0\0\x01\x08" + kid)),
                    )
                    body = body[:8] + atom(b"encv" if codec == b"avc1" else b"enca", original_body + sinf)
                if kind == b"moov":
                    if signal:
                        body += signal[1]
                    body += common_pssh(kid)
            rewritten.append(atom(kind, body))
        if not matched:
            raise ValueError("Missing CMAF initialization box.")
        return b"".join(rewritten)

    return transform(data, (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"))


def sample_sizes(tfhd, trun, media_offset):
    flags = uint(tfhd) & 0xffffff
    if not flags & 0x20000 or flags & ~0x2003a or len(tfhd) < 8:
        raise ValueError("Unsupported CMAF fragment base offset.")
    slot = 8 + 4 * ((bool(flags & 2)) + (bool(flags & 8)))
    default_size = uint(tfhd, slot) if flags & 16 else 0
    flags = uint(trun) & 0xffffff
    count = uint(trun, 4)
    if not flags & 1 or flags & ~0xf05 or uint(trun, 8) != media_offset or not 0 < count <= 100_000:
        raise ValueError("Unsupported CMAF sample table.")
    stride = 4 * ((bool(flags & 0x100)) + (bool(flags & 0x200))
                  + (bool(flags & 0x400)) + (bool(flags & 0x800)))
    start = 12 + (4 if flags & 4 else 0)
    if start + count * stride != len(trun):
        raise ValueError("Incomplete CMAF sample table.")
    if flags & 0x200:
        size_offset = start + (4 if flags & 0x100 else 0)
        return [uint(trun, size_offset + i * stride) for i in range(count)]
    if not default_size:
        raise ValueError("CMAF sample sizes are unavailable.")
    return [default_size] * count


def encrypt_sample(sample, key, iv, video):
    cipher = Cipher(algorithms.AES(key), modes.CTR(iv + b"\0" * 8)).encryptor()
    if not video:
        return cipher.update(sample) + cipher.finalize(), iv

    output = bytearray()
    subsamples = bytearray()
    offset = 0
    while offset < len(sample):
        length = uint(sample, offset)
        end = offset + 4 + length
        if length < 1 or end > len(sample):
            raise ValueError("Invalid H.264 NAL length in CMAF sample.")
        # Keep the four-byte length and NAL header available to the decoder.
        output.extend(sample[offset:offset + 5])
        output.extend(cipher.update(sample[offset + 5:end]))
        subsamples.extend(pack(">HI", 5, length - 1))
        offset = end
    output.extend(cipher.finalize())
    auxiliary = iv + pack(">H", len(subsamples) // 6) + subsamples
    if len(auxiliary) > 255:
        raise ValueError("CMAF sample needs too many CENC subsamples.")
    return bytes(output), auxiliary


def protected_fragment(data, key, counter, video):
    parts = list(atoms(data))
    # FFmpeg DASH writes one run per segment. Drop the old SIDX because the
    # SegmentTemplate addresses whole segments and its byte lengths now differ.
    structure = [(kind, body) for kind, body in parts if kind != b"sidx"]
    if [kind for kind, _ in structure] != [b"styp", b"moof", b"mdat"]:
        raise ValueError("Unsupported CMAF segment structure.")
    (_, styp), (_, moof), (_, mdat) = structure
    boxes = list(atoms(moof))
    if [kind for kind, _ in boxes] != [b"mfhd", b"traf"]:
        raise ValueError("Unsupported CMAF fragment structure.")
    mfhd, traf = atom(*boxes[0]), list(atoms(boxes[1][1]))
    if [kind for kind, _ in traf] != [b"tfhd", b"tfdt", b"trun"]:
        raise ValueError("Unsupported CMAF track fragment.")
    (_, tfhd), (_, tfdt), (_, trun) = traf
    sizes = sample_sizes(tfhd, trun, len(moof) + 16)
    if any(size <= 0 for size in sizes) or sum(sizes) != len(mdat):
        raise ValueError("CMAF samples do not cover the media payload.")
    entries, ciphertext = [], []
    offset = 0
    for size in sizes:
        counter += 1
        encrypted, auxiliary = encrypt_sample(mdat[offset:offset + size], key, pack(">Q", counter), video)
        entries.append(auxiliary)
        ciphertext.append(encrypted)
        offset += size
    senc = atom(b"senc", pack(">II", 2 if video else 0, len(sizes)) + b"".join(entries))
    saiz = atom(b"saiz", b"\0" * 5 + pack(">I", len(entries)) + bytes(map(len, entries)))
    prefix = atom(b"tfhd", tfhd) + atom(b"tfdt", tfdt)
    # The auxiliary offset points from the start of MOOF to the first sample IV.
    iv_offset = 8 + len(mfhd) + 8 + len(prefix) + 8 + len(trun) + len(saiz) + 20 + 16
    saio = atom(b"saio", pack(">III", 0, 1, iv_offset))
    data_offset = iv_offset + len(senc) - 16 + 8
    trun = trun[:8] + pack(">I", data_offset) + trun[12:]
    fragment = atom(b"moof", mfhd + atom(b"traf", prefix + atom(b"trun", trun) + saiz + saio + senc))
    return atom(b"styp", styp) + fragment + atom(b"mdat", b"".join(ciphertext)), counter


def protected_manifest(path, kid, signal=None):
    root = ET.parse(path).getroot()
    if root.tag != f"{{{MPD}}}MPD" or root.get("type") != "static":
        raise ValueError("Expected a static DASH manifest.")
    periods = root.findall(f"{{{MPD}}}Period")
    if len(periods) != 1:
        raise ValueError("Expected one DASH period.")
    period = periods[0]
    reps = {}
    for adaptation in period.findall(f"{{{MPD}}}AdaptationSet"):
        representations = adaptation.findall(f"{{{MPD}}}Representation")
        if not representations and adaptation.get("contentType") == "audio":
            period.remove(adaptation)
            continue
        if len(representations) != 1:
            raise ValueError("Expected one CMAF representation per adaptation.")
        rep = representations[0]
        identity, codec = rep.get("id"), rep.get("codecs", "")
        codec_type = b"avc1" if codec.startswith("avc1.") else b"mp4a" if codec == "mp4a.40.2" else None
        if identity not in ("0", "1") or identity in reps or codec_type is None:
            raise ValueError("Unexpected CMAF representation.")
        template = rep.find(f"{{{MPD}}}SegmentTemplate")
        if (template is None or template.get("initialization") != INIT or
                template.get("media") != MEDIA or template.get("startNumber") != "1"):
            raise ValueError("Unexpected CMAF segment addressing.")
        timeline = template.find(f"{{{MPD}}}SegmentTimeline")
        if timeline is None or not len(timeline):
            raise ValueError("Missing CMAF segment timeline.")
        count = 0
        for segment in timeline:
            repeat = int(segment.get("r", "0"))
            if segment.tag != f"{{{MPD}}}S" or int(segment.get("d", "0")) <= 0 or repeat < 0:
                raise ValueError("Unsupported CMAF segment timeline.")
            count += repeat + 1
        reps[identity] = codec_type, count
        protection = ET.Element(f"{{{MPD}}}ContentProtection", {
            "schemeIdUri": "urn:mpeg:dash:mp4protection:2011", "value": "cenc",
            f"{{{CENC}}}default_KID": str(UUID(bytes=kid)),
        })
        adaptation.insert(0, protection)
        system = ET.Element(f"{{{MPD}}}ContentProtection", {"schemeIdUri": f"urn:uuid:{COMMON}"})
        ET.SubElement(system, f"{{{CENC}}}pssh").text = b64encode(common_pssh(kid)).decode("ascii")
        adaptation.insert(1, system)
        if signal:
            system_id, pssh = signal
            system = ET.Element(f"{{{MPD}}}ContentProtection", {"schemeIdUri": f"urn:uuid:{system_id}"})
            ET.SubElement(system, f"{{{CENC}}}pssh").text = b64encode(pssh).decode("ascii")
            adaptation.insert(2, system)
    if "0" not in reps or reps["0"][0] != b"avc1" or ("1" in reps and reps["1"][0] != b"mp4a"):
        raise ValueError("Unexpected video or audio tracks in the retained cut.")
    return root, reps


def package(source, destination, stopping=None, *, generation=None, signal=None):
    """Publish a new ciphertext-only generation and return its in-memory credentials."""
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("The protected generation already exists.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    encrypted = Path(mkdtemp(prefix=".protected-cipher-", dir=destination.parent))
    try:
        with TemporaryDirectory(prefix=".protected-clear-", dir=destination.parent) as scratch:
            generation = generation or GenerationKey(token_bytes(16), token_bytes(16))
            _prepare(source, Path(scratch), encrypted, stopping, generation, signal)
        encrypted.rename(destination)
    except BaseException:
        rmtree(encrypted)
        raise
    return generation


def _prepare(source, clear, encrypted, stopping, generation, signal):
    manifest = clear / "dash.mpd"
    result = run_media([
        *LOCAL_FFMPEG, "-v", "error", "-i", str(source), "-map", "0:V:0", "-map", "0:a:0?",
        "-map_metadata", "-1", "-map_chapters", "-1", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-threads", "2", "-c:v", "libx264", "-preset", "fast", "-crf", "22", "-pix_fmt", "yuv420p",
        "-maxrate", "8M", "-bufsize", "16M", "-sc_threshold", "0",
        "-force_key_frames", "expr:gte(t,n_forced*4)", "-c:a", "aac", "-b:a", "128k", "-ac", "2",
        "-f", "dash", "-format_options", "movflags=+cmaf", "-seg_duration", "4",
        "-use_template", "1", "-use_timeline", "1", "-adaptation_sets", "id=0,streams=v id=1,streams=a",
        manifest.as_posix(),
    ], timeout=14400, stopping=stopping)
    if result.returncode or not manifest.is_file():
        raise ValueError("Unable to prepare protected inputs from the retained cut.")
    root, reps = protected_manifest(manifest, generation.kid, signal)
    for identity, (codec, _) in reps.items():
        name = INIT.replace("$RepresentationID$", identity)
        (encrypted / name).write_bytes(protected_init((clear / name).read_bytes(), codec, generation.kid, signal))
    # Keep provider-supplied keys in a separate IV space from local Clear Key.
    counter = 1 << 63 if signal else 0
    segments = dict.fromkeys(reps, 0)
    inputs = []
    for path in clear.iterdir():
        if match := CHUNK.fullmatch(path.name):
            identity, number = match.groups()
            inputs.append((identity, int(number), path))
    for identity, number, path in sorted(inputs):
        if identity not in reps or number != segments[identity] + 1 or path.stat().st_size > MAX_FRAGMENT:
            raise ValueError("Unexpected CMAF segment number or size.")
        if stopping is not None and stopping.is_set():
            raise InterruptedError("The service is closing.")
        fragment, counter = protected_fragment(path.read_bytes(), generation.key, counter, reps[identity][0] == b"avc1")
        (encrypted / path.name).write_bytes(fragment)
        segments[identity] += 1
    if any(segments[identity] != count for identity, (_, count) in reps.items()):
        raise ValueError("The protected DASH generation is incomplete.")
    if stopping is not None and stopping.is_set():
        raise InterruptedError("The service is closing.")
    ET.ElementTree(root).write(encrypted / manifest.name, encoding="utf-8", xml_declaration=True)
