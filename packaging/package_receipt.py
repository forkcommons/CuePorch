"""Record the exact native build inputs and package bytes before installation."""

import argparse
import hashlib
from importlib.metadata import distributions
import json
from pathlib import Path
import platform
import subprocess
import sys


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def record(root, artifact):
    def output(*command):
        return subprocess.check_output(command, cwd=root, text=True, encoding="utf8").strip()

    manifests = ("ui/package-lock.json", "native/Cargo.lock", "requirements.txt")
    package = json.loads((root / "ui/package.json").read_text(encoding="utf8"))
    encoder = root / "build/media-tools" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    return {
        "version": package["version"], "commit": output("git", "rev-parse", "HEAD"),
        "git_tree": output("git", "rev-parse", "HEAD^{tree}"),
        "platform": platform.system(), "machine": platform.machine(),
        "artifact": artifact.name, "bytes": artifact.stat().st_size, "sha256": sha256(artifact),
        "python": platform.python_version(), "node": output("node", "--version"),
        "rustc": output("rustc", "--version"), "ffmpeg_sha256": sha256(encoder),
        "manifests": {name: sha256(root / name) for name in manifests},
        "python_build_environment": sorted((dist.metadata["Name"], dist.version) for dist in distributions()
                                           if dist.metadata.get("Name")),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    artifacts = [path for suffix in ("*.deb", "*.pkg", "*-Setup.exe") for path in args.directory.glob(suffix)]
    if len(artifacts) != 1:
        parser.error("Expected one native package for this runner.")
    receipt = record(Path(__file__).resolve().parents[1], artifacts[0])
    (args.directory / "package-receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf8")
