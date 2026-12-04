"""Run real deployment backup and restore for the installed slide rehearsal."""

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy import recovery


def main():
    original, restored = (Path(value).resolve() for value in sys.argv[1:])
    host = Path(os.environ["RUNNER_TEMP"]) / "video-host"
    snapshot = original.with_name("host-snapshot")
    recovery.backup(host, original / "collection", original / "institution.sqlite", snapshot)
    try:
        recovery.restore(snapshot, restored, 29000, 21935)
    finally:
        if (restored / "compose.yml").is_file():
            recovery.compose(restored, "down", "--volumes")


if __name__ == "__main__":
    main()
