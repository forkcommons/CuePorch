"""Record native build inputs and check package bytes against their receipt."""

import argparse
import hashlib
from importlib.metadata import distributions
import json
from pathlib import Path
import platform
import subprocess
import sys

from release_identity import ROOT, release_version


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def command_output(root, *command):
    return subprocess.check_output(command, cwd=root, text=True, encoding="utf8").strip()


def source_identity(root):
    diff = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=root)
    if diff.returncode not in (0, 1):
        diff.check_returncode()
    untracked = command_output(root, "git", "ls-files", "--others", "--exclude-standard", "-z")
    return {
        "version": release_version(root),
        "commit": command_output(root, "git", "rev-parse", "HEAD"),
        "git_tree": command_output(root, "git", "rev-parse", "HEAD^{tree}"),
        "source_dirty": diff.returncode == 1 or bool(untracked),
    }


def build_inputs(root):
    manifests = ("ui/package-lock.json", "native/Cargo.lock", "requirements.txt")
    encoder = root / "build/media-tools" / ("ffmpeg.exe" if sys.platform == "win32" else "ffmpeg")
    return {
        "platform": platform.system(), "machine": platform.machine(),
        "python": platform.python_version(), "node": command_output(root, "node", "--version"),
        "rustc": command_output(root, "rustc", "--version"), "ffmpeg_sha256": sha256(encoder),
        "manifests": {name: sha256(root / name) for name in manifests},
        "python_build_environment": sorted((dist.metadata["Name"], dist.version) for dist in distributions()
                                           if dist.metadata.get("Name")),
    }


def write_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf8")
    tmp.replace(path)


def write_package_receipt(directory, inputs, artifact, signatures):
    receipt = {
        **inputs,
        "artifact": artifact.name,
        "bytes": artifact.stat().st_size,
        "sha256": sha256(artifact),
        "windows_signing": signatures,
    }
    write_json(directory / "package-receipt.json", receipt)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    artifacts = [path for suffix in ("*.deb", "*.pkg", "*-Setup.exe") for path in args.directory.glob(suffix)]
    if len(artifacts) != 1:
        parser.error("Expected one native package for this runner.")
    receipt = json.loads((args.directory / "package-receipt.json").read_text(encoding="utf8"))
    artifact = artifacts[0]
    if receipt["version"] != release_version(ROOT):
        parser.error("Package receipt version differs from the source version.")
    if (receipt["artifact"], receipt["bytes"], receipt["sha256"]) != (
        artifact.name, artifact.stat().st_size, sha256(artifact)
    ):
        parser.error("Package bytes differ from the build receipt.")
    print(f"Verified {artifact.name} SHA-256 {receipt['sha256']}")
