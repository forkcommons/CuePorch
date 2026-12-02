"""Count specific FFmpeg errors from fixture logs without exposing signed URLs."""

import json
from pathlib import Path
import sys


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


def main(directory):
    result = {"encoder_logs": 0, "combined_signal_counts": {name: 0 for name in PATTERNS}}
    for path in directory.glob("*.log"):
        result["encoder_logs"] += 1
        transcript = path.read_text(encoding="utf8", errors="replace")
        for name, phrase in PATTERNS.items():
            result["combined_signal_counts"][name] += transcript.count(phrase)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
