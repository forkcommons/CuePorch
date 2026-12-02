"""Check the separately installed, pinned caption runtime with synthetic speech."""

import argparse
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from textflowkit.core.whistle_assets import (
    NEEDLE_BINARY_REVISION, WHISTLE_MODEL_REVISION, current_platform, ensure_assets,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("speech", type=Path)
    parser.add_argument("receipt", type=Path)
    parser.add_argument("--download-pinned-assets", action="store_true")
    options = parser.parse_args()
    runtime_version = version("textflowkit")
    if runtime_version != "0.1.19":
        raise RuntimeError(f"Expected TextFlowKit 0.1.19, found {runtime_version}.")
    if options.download_pinned_assets:
        ensure_assets(offline=False)
    binary, model = ensure_assets(offline=True)
    env = dict(os.environ, TEXTFLOWKIT_OFFLINE="1")
    cli = "from textflowkit.cli import main; raise SystemExit(main())"
    with TemporaryDirectory() as output:
        subprocess.run([sys.executable, "-c", cli, "transcribe", str(options.speech.resolve()), "--language", "en",
                        "--engine", "whistle", "--formats", "vtt", "--output-dir", output],
                       env=env, check=True, timeout=120)
        vtt, = Path(output).rglob("*.vtt")
        transcript = vtt.read_text(encoding="utf8")
    if not all(phrase in transcript.lower() for phrase in ("council", "public session", "the meeting is open")):
        raise RuntimeError("The offline Whistle preflight did not transcribe the synthetic meeting.")
    options.receipt.write_text(json.dumps({
        "textflowkit_version": runtime_version,
        "platform": current_platform(),
        "offline_inference": True,
        "model_revision": WHISTLE_MODEL_REVISION,
        "model_sha256": sha256(model.read_bytes()).hexdigest(),
        "needle_revision": NEEDLE_BINARY_REVISION,
        "needle_sha256": sha256(binary.read_bytes()).hexdigest(),
        "speech_sha256": sha256(options.speech.read_bytes()).hexdigest(),
        "transcript": transcript,
    }, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
