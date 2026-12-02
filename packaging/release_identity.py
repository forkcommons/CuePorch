"""Validate the native release version against the dependency manifests."""

import json
from pathlib import Path
import re
import tomllib

ROOT = Path(__file__).resolve().parents[1]


def release_version(root=ROOT):
    cargo = tomllib.loads((root / "native/Cargo.toml").read_text(encoding="utf8"))
    package = cargo["package"]
    version = package["version"]
    if not re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", version):
        raise ValueError(f"Expected a numeric major.minor.patch version in native/Cargo.toml, got {version!r}")
    if any(int(part) > 65535 for part in version.split(".")):
        raise ValueError(f"Version {version} exceeds the Windows version resource range")

    npm = json.loads((root / "ui/package.json").read_text(encoding="utf8"))
    npm_lock = json.loads((root / "ui/package-lock.json").read_text(encoding="utf8"))
    cargo_lock = tomllib.loads((root / "native/Cargo.lock").read_text(encoding="utf8"))
    locked_versions = [entry["version"] for entry in cargo_lock["package"]
                       if entry["name"] == package["name"] and "source" not in entry]
    versions = {
        "ui/package.json": npm["version"],
        "ui/package-lock.json (version)": npm_lock["version"],
        "ui/package-lock.json (root package)": npm_lock["packages"][""]["version"],
        "native/Cargo.lock": locked_versions[0] if len(locked_versions) == 1 else locked_versions,
    }
    drift = [f"{name}: {actual!r}" for name, actual in versions.items() if actual != version]
    if drift:
        raise ValueError(f"Expected CuePorch {version} from native/Cargo.toml in " + "; ".join(drift))
    return version


if __name__ == "__main__":
    try:
        print(release_version())
    except (KeyError, ValueError) as error:
        raise SystemExit(f"Release identity check failed: {error}") from error
