"""Count specific FFmpeg errors from fixture logs without exposing signed URLs."""

import json
from pathlib import Path
import re
import sys
from collections import Counter


PATTERNS = {
    "connection_refused": "Connection refused",
    "connection_timed_out": "Connection timed out",
    "permission_denied": "Permission denied",
    "server_error": "Server error",
    "could_not_write_header": "Could not write header",
    "resource_unavailable": "Resource temporarily unavailable",
    "protocol_not_whitelisted": "not on whitelist",
    "blocked_extension": "not in allowed_segment_extensions",
    "invalid_media": "Invalid data found",
    "segment_open_failed": "Failed to open segment",
    "stream_parameters_missing": "Could not find codec parameters",
    "rtmp_publish_rejected": "Publish.BadName",
    "rtmp_handshake_failed": "Cannot read RTMP handshake",
    "disk_missing": "No such file or directory",
    "input_output_error": "Input/output error",
    "missing_mapped_streams": "matches no streams",
    "encoder_init_failed": "Error while opening encoder for output stream",
    "invalid_arguments": "Invalid argument",
    "filter_init_failed": "Error reinitializing filters",
    "output_context_failed": "Unable to find a suitable output format",
    "output_open_failed": "Error opening output file",
    "stream_selection_failed": "Invalid stream specifier",
    "flv_output_opened": "Output #0, flv",
    "relay_playlist_opened": "Input #0, hls",
    "frame_progress": "frame=",
}


RELAY_WORDS = frozenset("""
    protocol rtmp rtmps tcp tls unknown option not found supported unsupported
    opening output input mux muxer encoder decoder error invalid conversion failed
    stream streams mapping video audio codec h264 aac libx264 copy format
    filter frame parameters dimensions permission denied interrupted timeout
    handshake refused connection reset closed broken pipe end of file header
    address cannot could unable to write initialize tag compatible with flv
    avio avformat sample rate channels eof abort nothing was written
""".split())


def relay_tail(transcript):
    if "relay-master.m3u8" not in transcript:
        return ""
    _, separator, tail = transcript.rpartition("Input #0, hls")
    if not separator:
        return ""
    summaries = []
    for line in tail.splitlines():
        words = [word for word in re.findall(r"[a-z0-9]+", line.lower()) if word in RELAY_WORDS]
        if words:
            summaries.append(" ".join(words[:20]))
    return " / ".join(summaries[-4:])


def process_exits(path):
    p = Path(path)
    if not p.exists():
        return {}
    pat = re.compile(r'^\d+<(?:ffmpeg|ffmpeg-linux-x86)>\s+\+\+\+ (?:exited with (\d+)|killed by (SIG[A-Z0-9]+))')
    out = Counter()
    with p.open() as fh:
        for line in fh:
            m = pat.match(line)
            if m:
                code, sig = m.groups()
                out[int(code) if code else sig] += 1
    return out


def main(directory):
    result = {"encoder_logs": 0, "combined_signal_counts": {name: 0 for name in PATTERNS}}
    tails = Counter()
    for path in directory.glob("*.log"):
        result["encoder_logs"] += 1
        transcript = path.read_text(encoding="utf8", errors="replace")
        summary = relay_tail(transcript)
        if summary:
            tails[summary] += 1
        for name, phrase in PATTERNS.items():
            result["combined_signal_counts"][name] += transcript.count(phrase)
    result["ffmpeg_process_exits"] = process_exits(directory.parent / "relay-process-exits")
    result["relay_tail_counts"] = dict(tails.most_common(12))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
